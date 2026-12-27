import base64
import binascii
import json
from datetime import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import F
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from django.views.decorators.http import require_POST

from organizations.decorators import org_admin_required, org_member_required

from .grading import CODING_LANGUAGE, SUBMIT_GRACE, clean_answers, close_if_expired, finalize_attempt, grade_attempt
from .models import Assessment, AssessmentAssignment, AssessmentAttempt, Cohort, ProctoringLog

MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
MAX_DURATION_MINUTES = 600


# --- Student Views ---

@login_required
def assessment_list(request):
    """
    List of assessments assigned to the user's cohort(s).
    """
    if not request.user_org:
        # User not in an organization
        return render(request, 'assessments/list.html', {
            'assignments': [],
            'attempt_dict': {},
            'no_org': True
        })

    user_cohorts = request.user.cohorts.filter(organization=request.user_org)
    assignments = list(
        AssessmentAssignment.objects.filter(cohort__in=user_cohorts)
        .select_related('assessment')
        .distinct()
    )
    attempts = AssessmentAttempt.objects.filter(
        user=request.user, assignment__in=assignments
    ).select_related('assignment__assessment')
    attempt_dict = {a.assignment_id: close_if_expired(a) for a in attempts}

    # Someone added to the cohort after the test was assigned has no attempt yet
    for assignment in assignments:
        if assignment.id not in attempt_dict:
            attempt_dict[assignment.id], _ = AssessmentAttempt.objects.get_or_create(
                assignment=assignment, user=request.user
            )

    context = {
        'assignments': assignments,
        'attempt_dict': attempt_dict,
        'now': timezone.now(),
    }
    return render(request, 'assessments/list.html', context)


def _get_attempt(request, attempt_id):
    return get_object_or_404(
        AssessmentAttempt.objects.select_related('assignment__assessment__organization'),
        id=attempt_id,
        user=request.user,
        assignment__assessment__organization=request.user_org,
    )


@login_required
@org_member_required
def take_assessment(request, attempt_id):
    """
    The main interface for taking an assessment.
    """
    attempt = close_if_expired(_get_attempt(request, attempt_id))
    assignment = attempt.assignment
    now = timezone.now()

    if attempt.is_finished:
        messages.info(request, "You have already submitted this assessment.")
        return redirect('assessments:list')
    if now < assignment.start_window:
        messages.info(request, "This assessment hasn't opened yet.")
        return redirect('assessments:list')
    if attempt.status == 'PENDING':
        if now >= assignment.end_window:
            messages.info(request, "This assessment has closed.")
            return redirect('assessments:list')
        # Start the clock once, even if two tabs open together
        AssessmentAttempt.objects.filter(pk=attempt.pk, status='PENDING').update(
            status='IN_PROGRESS', start_time=now
        )
        attempt.refresh_from_db()

    assessment = assignment.assessment
    answers = attempt.answers or {}
    coding_problems = list(assessment.coding_problems.prefetch_related('code_templates'))
    for problem in coding_problems:
        starter = next((t.template_code for t in problem.code_templates.all() if t.language == CODING_LANGUAGE), '')
        problem.saved_code = answers.get(f'cp_{problem.pk}', starter)
    aptitude_problems = list(assessment.aptitude_problems.all())
    for problem in aptitude_problems:
        problem.saved_answer = answers.get(f'ap_{problem.pk}', '')

    context = {
        'attempt': attempt,
        'assessment': assessment,
        'coding_problems': coding_problems,
        'aptitude_problems': aptitude_problems,
        'remaining_seconds': max(0, int((attempt.deadline - timezone.now()).total_seconds())),
    }
    return render(request, 'assessments/take.html', context)


@login_required
@org_member_required
@require_POST
def save_answers(request, attempt_id):
    """Autosave: keep the student's current answers without submitting."""
    attempt = _get_attempt(request, attempt_id)
    if attempt.status != 'IN_PROGRESS' or timezone.now() > attempt.deadline + SUBMIT_GRACE:
        return JsonResponse({'error': 'This assessment is closed.'}, status=409)
    answers = clean_answers(attempt.assignment.assessment, request.POST)
    AssessmentAttempt.objects.filter(pk=attempt.pk, status='IN_PROGRESS').update(answers=answers)
    return JsonResponse({
        'status': 'saved',
        'remaining_seconds': max(0, int((attempt.deadline - timezone.now()).total_seconds())),
    })


@login_required
@org_member_required
@require_POST
def submit_assessment(request, attempt_id):
    """
    Handle assessment submission and scoring.
    """
    attempt = _get_attempt(request, attempt_id)
    if attempt.status != 'IN_PROGRESS':
        return redirect('assessments:list')

    now = timezone.now()
    if now > attempt.deadline + SUBMIT_GRACE:
        # Too late to change answers: grade what was autosaved in time
        attempt = finalize_attempt(attempt, auto=True)
        messages.warning(request, "Time was up, so your last saved answers were submitted.")
    else:
        answers = clean_answers(attempt.assignment.assessment, request.POST)
        attempt = finalize_attempt(attempt, answers=answers, auto=now >= attempt.deadline)
        messages.success(request, f"Assessment '{attempt.assignment.assessment.title}' submitted successfully!")
    return redirect('assessments:list')


def _decode_snapshot(data_url):
    """Return JPEG/PNG bytes and extension from a data URL, or None if it isn't one."""
    if not isinstance(data_url, str):
        return None
    header, sep, body = data_url.partition(';base64,')
    ext = {'data:image/jpeg': 'jpg', 'data:image/png': 'png'}.get(header)
    if not sep or not ext or len(body) > MAX_SNAPSHOT_BYTES * 4 // 3 + 4:
        return None
    try:
        raw = base64.b64decode(body, validate=True)
    except (binascii.Error, ValueError):
        return None
    if not raw.startswith((b'\xff\xd8\xff', b'\x89PNG\r\n\x1a\n')):
        return None
    return raw, ext


@login_required
@org_member_required
@require_POST
def log_proctoring_event(request, attempt_id):
    attempt = _get_attempt(request, attempt_id)
    if attempt.status != 'IN_PROGRESS':
        return JsonResponse({'error': 'This assessment is closed.'}, status=409)
    try:
        data = json.loads(request.body)
    except (ValueError, UnicodeDecodeError):
        return JsonResponse({'error': 'Invalid request.'}, status=400)
    if not isinstance(data, dict) or data.get('event_type') not in dict(ProctoringLog.EVENT_TYPE_CHOICES):
        return JsonResponse({'error': 'Unknown event.'}, status=400)

    event_type = data['event_type']
    log = ProctoringLog.objects.create(
        attempt=attempt, event_type=event_type, details=str(data.get('details') or '')[:500]
    )
    if event_type == 'WEBCAM_SNAPSHOT':
        snapshot = _decode_snapshot(data.get('snapshot'))
        if snapshot:
            raw, ext = snapshot
            log.snapshot.save(f'snap_{log.id}.{ext}', ContentFile(raw), save=True)
    elif event_type == 'BLUR':
        AssessmentAttempt.objects.filter(pk=attempt.pk).update(tab_switch_count=F('tab_switch_count') + 1)
    return JsonResponse({'status': 'logged'})


# --- Manager/Admin Views ---

@login_required
@org_admin_required
def manage_cohorts(request):
    """
    List all cohorts in the organization.
    """
    cohorts = request.user_org.cohorts.all()
    return render(request, 'assessments/manage/cohorts.html', {'cohorts': cohorts})

@login_required
@org_admin_required
def create_cohort(request):
    """
    Create a new cohort.
    """
    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()[:200]
        description = (request.POST.get('description') or '').strip()
        if not name:
            messages.error(request, "Give the cohort a name.")
        else:
            try:
                with transaction.atomic():
                    cohort = Cohort.objects.create(
                        organization=request.user_org,
                        name=name,
                        description=description
                    )
            except IntegrityError:
                messages.error(request, f"You already have a cohort called '{name}'.")
                return render(request, 'assessments/manage/create_cohort.html')
            messages.success(request, f"Cohort '{name}' created successfully.")
            return redirect('assessments:cohort_detail', cohort_id=cohort.id)
    return render(request, 'assessments/manage/create_cohort.html')

@login_required
@org_admin_required
def cohort_detail(request, cohort_id):
    """
    View details and manage members of a cohort.
    """
    cohort = get_object_or_404(Cohort, id=cohort_id, organization=request.user_org)
    all_members = request.user_org.memberships.filter(is_active=True).select_related('user')
    
    if request.method == 'POST':
        action = request.POST.get('action')
        user_id = request.POST.get('user_id')
        # Only this organization's own active members, whatever id is posted
        member = None
        if str(user_id or '').isdigit():
            member = all_members.filter(user_id=user_id).first()
        if action == 'add':
            if member:
                cohort.members.add(member.user)
            else:
                messages.error(request, "That person isn't an active member of your organization.")
        elif action == 'remove' and str(user_id or '').isdigit():
            cohort.members.remove(int(user_id))
        return redirect('assessments:cohort_detail', cohort_id=cohort.id)

    return render(request, 'assessments/manage/cohort_detail.html', {
        'cohort': cohort,
        'all_members': all_members,
        'cohort_member_ids': cohort.members.values_list('id', flat=True)
    })

@login_required
@org_admin_required
def manage_assessments(request):
    """
    List all assessments created by the organization.
    """
    assessments = request.user_org.assessments.all()
    return render(request, 'assessments/manage/assessments.html', {'assessments': assessments})

@login_required
@org_admin_required
def create_assessment(request):
    """
    Create a new assessment template.
    """
    from practice.models import Problem as CodingProblem
    from aptitude.models import AptitudeProblem

    if request.method == 'POST':
        title = (request.POST.get('title') or '').strip()[:255]
        description = (request.POST.get('description') or '').strip()
        try:
            duration = int(request.POST.get('duration') or 60)
        except ValueError:
            duration = 0
        
        coding_ids = [i for i in request.POST.getlist('coding_problems') if i.isdigit()]
        aptitude_ids = [i for i in request.POST.getlist('aptitude_problems') if i.isdigit()]

        if not title:
            messages.error(request, "Give the assessment a title.")
        elif not 1 <= duration <= MAX_DURATION_MINUTES:
            messages.error(request, f"Duration must be between 1 and {MAX_DURATION_MINUTES} minutes.")
        elif not (coding_ids or aptitude_ids):
            messages.error(request, "Pick at least one question.")
        else:
            assessment = Assessment.objects.create(
                organization=request.user_org,
                title=title,
                description=description,
                duration_minutes=duration,
                created_by=request.user
            )
            assessment.coding_problems.set(CodingProblem.objects.filter(id__in=coding_ids))
            assessment.aptitude_problems.set(AptitudeProblem.objects.filter(id__in=aptitude_ids))
            messages.success(request, f"Assessment '{title}' created.")
            return redirect('assessments:manage_assessments')
            
    context = {
        'coding_problems': CodingProblem.objects.filter(is_active=True),
        'aptitude_problems': AptitudeProblem.objects.all(),
    }
    return render(request, 'assessments/manage/create_assessment.html', context)

def _parse_local_datetime(value):
    """Parse a datetime-local form value as the site's time zone; None if invalid."""
    try:
        parsed = parse_datetime(value or '')
    except ValueError:
        return None
    if isinstance(parsed, datetime) and timezone.is_naive(parsed):
        parsed = timezone.make_aware(parsed)
    return parsed


@login_required
@org_admin_required
def assign_assessment(request, assessment_id):
    """
    Assign an assessment to a cohort.
    """
    assessment = get_object_or_404(Assessment, id=assessment_id, organization=request.user_org)
    cohorts = request.user_org.cohorts.all()
    
    if request.method == 'POST':
        cohort_id = request.POST.get('cohort_id')
        start_window = _parse_local_datetime(request.POST.get('start_window'))
        end_window = _parse_local_datetime(request.POST.get('end_window'))

        if not (str(cohort_id or '').isdigit() and start_window and end_window):
            messages.error(request, "Choose a cohort and valid start and end times.")
        elif end_window <= start_window:
            messages.error(request, "The end time must be after the start time.")
        elif end_window <= timezone.now():
            messages.error(request, "The end time is already in the past.")
        else:
            cohort = get_object_or_404(Cohort, id=cohort_id, organization=request.user_org)
            assignment = AssessmentAssignment.objects.create(
                assessment=assessment,
                cohort=cohort,
                start_window=start_window,
                end_window=end_window,
                assigned_by=request.user
            )
            
            # Pre-create attempts for all cohort members
            for member in cohort.members.all():
                AssessmentAttempt.objects.get_or_create(
                    assignment=assignment,
                    user=member
                )
                
            messages.success(request, f"Assigned '{assessment.title}' to '{cohort.name}'.")
            return redirect('assessments:manage_assessments')
            
    return render(request, 'assessments/manage/assign_assessment.html', {
        'assessment': assessment,
        'cohorts': cohorts
    })

@login_required
@org_admin_required
def assignment_results(request, assignment_id):
    """
    Leaderboard and detailed results for an assignment.
    """
    assignment = get_object_or_404(AssessmentAssignment, id=assignment_id, assessment__organization=request.user_org)
    if request.method == 'POST':
        # Re-run code that couldn't be graded earlier (e.g. the code runner was down)
        attempt = get_object_or_404(assignment.attempts, id=request.POST.get('attempt_id') or 0)
        if attempt.is_finished:
            attempt = grade_attempt(attempt)
            if attempt.needs_manual_review:
                messages.warning(request, "Some code still couldn't be run. Try again later.")
            else:
                messages.success(request, f"Re-graded {attempt.user.username}: {attempt.total_score:g} points.")
        return redirect('assessments:assignment_results', assignment_id=assignment.id)

    # Close attempts abandoned past their deadline. Grading can run code, so only a few
    # per page view; the rest close on the next refresh or when the student returns.
    open_attempts = assignment.attempts.filter(status='IN_PROGRESS').select_related('assignment__assessment')
    for attempt in open_attempts[:3]:
        close_if_expired(attempt)

    attempts = assignment.attempts.select_related('user').order_by('-total_score', 'submit_time')
    
    return render(request, 'assessments/manage/results.html', {
        'assignment': assignment,
        'attempts': attempts
    })
