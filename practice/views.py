import json
import ast
import re
import requests
import os
import tempfile
import subprocess
import time
import sys
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.contrib.admin.views.decorators import staff_member_required
from django.http import JsonResponse, HttpResponseBadRequest
from django.db import transaction
from django.db.models import Q, Count, Prefetch, F
from django.utils import timezone
from django.contrib import messages
from django.core.paginator import Paginator

from .models import (
    Problem, TestCase, CodeTemplate, Editorial, 
    Submission, UserProblemProgress, Topic, Company
)
from .forms import ProblemFilterForm, CodeSubmissionForm

# Import Django settings
from django.conf import settings
import logging

logger = logging.getLogger(__name__)

# JDoodle API Configuration
JD_EXECUTE_URL = "https://api.jdoodle.com/v1/execute"


# Failures of the runner itself, not of the student's code. These must never be
# recorded as a wrong submission.
SERVICE_ERRORS = {
    'not_configured': "The code runner isn't set up yet. Please try again later.",
    'quota': "The code runner has reached its daily limit. Please try again tomorrow.",
    'unavailable': "The code runner is unavailable right now. Please try again in a minute.",
}
# Stop well before the web server's own request timeout
MAX_JUDGE_SECONDS = 75


def _service_error(kind, details=''):
    return {'output': '', 'error': SERVICE_ERRORS[kind], 'details': details, 'service_error': True}


def _strip_type_annotations(code):
    """
    Remove type annotations from Python code so it runs on older Python
    versions (e.g. JDoodle's Python 3.6/3.7/3.8 which don't support
    built-in generic aliases like list[int], dict[str, int], etc.).
    Falls back to returning the original code if AST parsing fails.
    """
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return code

    class _AnnotationStripper(ast.NodeTransformer):
        def visit_FunctionDef(self, node):
            node.returns = None
            for arg in (
                node.args.args
                + node.args.posonlyargs
                + node.args.kwonlyargs
            ):
                arg.annotation = None
            if node.args.vararg:
                node.args.vararg.annotation = None
            if node.args.kwarg:
                node.args.kwarg.annotation = None
            self.generic_visit(node)
            return node

        def visit_AsyncFunctionDef(self, node):
            return self.visit_FunctionDef(node)

        def visit_AnnAssign(self, node):
            # "x: int = 5" -> "x = 5"; bare "x: int" -> removed
            if node.value is not None:
                new_node = ast.Assign(
                    targets=[node.target],
                    value=node.value,
                    lineno=node.lineno,
                    col_offset=node.col_offset,
                )
                return ast.fix_missing_locations(new_node)
            return None  # pure annotation with no value; drop it

    try:
        new_tree = _AnnotationStripper().visit(tree)
        ast.fix_missing_locations(new_tree)
        return ast.unparse(new_tree)
    except Exception:
        return code


def _parse_structured_value(text):
    """
    Parse output/expected strings into comparable Python values.
    Supports JSON-like and Python-literal-like values.
    """
    value = (text or "").strip()
    if value == "":
        return ""

    low = value.lower()
    if low == "true":
        return True
    if low == "false":
        return False
    if low in {"null", "none"}:
        return None

    try:
        return json.loads(value)
    except Exception:
        pass

    try:
        return ast.literal_eval(value)
    except Exception:
        return value


def _is_two_sum_problem(problem):
    """
    Identify Two Sum robustly by canonical number/title/slug.
    """
    if not problem:
        return False
    title = (problem.title or "").strip().lower()
    slug = (problem.slug or "").strip().lower()
    return problem.problem_number == 1 or title == "two sum" or "two-sum" in slug


def _validate_two_sum_output(output, test_input):
    """
    Validate any correct index pair for Two Sum.
    Returns:
      True/False when validation is possible,
      None when input/output cannot be parsed.
    """
    try:
        lines = [ln.strip() for ln in (test_input or "").splitlines() if ln.strip()]
        if len(lines) < 2:
            return None

        nums = _parse_structured_value(lines[0])
        target = _parse_structured_value(lines[1])
        ans = _parse_structured_value(output)

        if not isinstance(nums, list) or len(nums) < 2:
            return None
        if not isinstance(target, int):
            try:
                target = int(target)
            except Exception:
                return None
        if not isinstance(ans, list) or len(ans) != 2:
            return False

        i, j = ans[0], ans[1]
        if not isinstance(i, int) or not isinstance(j, int):
            return False
        if i == j:
            return False
        if i < 0 or j < 0 or i >= len(nums) or j >= len(nums):
            return False

        return nums[i] + nums[j] == target
    except Exception:
        return None


def outputs_match(output, expected, problem=None, test_input=None):
    """
    Compare output and expected values with tolerant normalization.
    """
    if _is_two_sum_problem(problem):
        valid = _validate_two_sum_output(output, test_input)
        if valid is not None:
            return valid

    left = _parse_structured_value(output)
    right = _parse_structured_value(expected)
    return left == right


def _is_supported_language(problem, language):
    """
    Validate requested language against template-configured languages per problem.
    Falls back to global language choices when a problem has no templates.
    """
    requested = (language or "").strip()
    if not requested:
        return False

    configured = set(problem.code_templates.values_list("language", flat=True))
    if configured:
        return requested in configured

    allowed = {choice[0] for choice in CodeTemplate.LANGUAGE_CHOICES}
    return requested in allowed


def _extract_python_function_info(code):
    """
    Return (class_name, function_name) from user code.
    Detects both standalone functions and class-based (LeetCode-style) code.
    """
    text = code or ""
    # Check for class-based code (e.g., class Solution:)
    class_match = re.search(r"^\s*class\s+(\w+)", text, re.MULTILINE)
    if class_match:
        class_name = class_match.group(1)
        # Find the first non-dunder method inside the class
        method_match = re.search(
            r"^\s+def\s+(?!__(?:init|str|repr|del)__)([A-Za-z_]\w*)\s*\(",
            text, re.MULTILINE
        )
        if method_match:
            return (class_name, method_match.group(1))

    # Standalone function
    fn_match = re.search(r"^\s*def\s+([A-Za-z_]\w*)\s*\(", text, re.MULTILINE)
    if fn_match:
        return (None, fn_match.group(1))

    return (None, None)


def _extract_python_function_name(code):
    """
    Return first top-level function name from user code.
    Backward-compatible wrapper.
    """
    _, fn_name = _extract_python_function_info(code)
    return fn_name


def _should_wrap_python_function(code):
    """
    Detect LeetCode-style function-only submissions.
    """
    text = code or ""
    return (
        "def " in text
        and "input(" not in text
        and "sys.stdin" not in text
        and "__name__" not in text
    )


def _build_python_harness(code, stdin):
    """
    Wrap function-only Python submissions so students only fill the placeholder.
    Reads each stdin line as one argument and prints normalized output.
    Supports both standalone functions and class-based (LeetCode-style) code.
    """
    class_name, fn_name = _extract_python_function_info(code)
    if not fn_name:
        return code

    # Build the function reference
    if class_name:
        fn_ref = f"{class_name}().{fn_name}"
    else:
        fn_ref = fn_name

    stdin_literal = repr(stdin or "")
    harness_body = f"""
import ast as __ast
import json as __json
import re as __re

def __parse_arg(__line):
    __line = (__line or "").strip()
    if __line == "":
        return ""
    __low = __line.lower()
    if __low == "true":
        return True
    if __low == "false":
        return False
    if __low in ("null", "none"):
        return None
    try:
        return __json.loads(__line)
    except Exception:
        pass
    try:
        return __ast.literal_eval(__line)
    except Exception:
        return __line

__raw = {stdin_literal}
__args = []
for __ln in __raw.splitlines():
    __ln = __ln.strip()
    if not __ln: continue
    __match = __re.match(r'^[A-Za-z_]\\w*\\s*=\\s*(.*)', __ln)
    if __match:
        __ln = __match.group(1)
    __args.append(__parse_arg(__ln))

if len(__args) == 1 and isinstance(__args[0], tuple):
    __args = list(__args[0])

__fn = {fn_ref}

try:
    __result = __fn(*__args)
except TypeError:
    __result = __fn(__args)

if isinstance(__result, bool):
    print("true" if __result else "false")
elif __result is None:
    print("null")
elif isinstance(__result, (list, dict)):
    print(__json.dumps(__result, separators=(",", ":")))
else:
    print(__result)
"""
    return (code or "") + harness_body


def problem_list(request):
    """
    Display list of all problems with filtering and search
    """
    problems = Problem.objects.filter(is_active=True).prefetch_related(
        'topics', 'companies'
    ).select_related('created_by')
    
    # Apply filters
    filter_form = ProblemFilterForm(request.GET)
    
    if filter_form.is_valid():
        # Difficulty filter
        difficulty = filter_form.cleaned_data.get('difficulty')
        if difficulty:
            problems = problems.filter(difficulty=difficulty)
        
        # Topic filter
        topic = filter_form.cleaned_data.get('topic')
        if topic:
            problems = problems.filter(topics=topic)
        
        # Company filter
        company = filter_form.cleaned_data.get('company')
        if company:
            problems = problems.filter(companies=company)
        
        # Search filter
        search = filter_form.cleaned_data.get('search')
        if search:
            problems = problems.filter(
                Q(title__icontains=search) |
                Q(description__icontains=search) |
                Q(problem_number__icontains=search)
            )
        
        # Status filter (only for authenticated users)
        if request.user.is_authenticated:
            status = filter_form.cleaned_data.get('status')
            if status:
                user_progress = UserProblemProgress.objects.filter(
                    user=request.user, status=status
                ).values_list('problem_id', flat=True)
                problems = problems.filter(id__in=user_progress)
    
    # Get user progress for authenticated users
    user_progress = {}
    if request.user.is_authenticated:
        progress_qs = UserProblemProgress.objects.filter(
            user=request.user,
            problem__in=problems
        ).select_related('problem')
        user_progress = {p.problem_id: p.status for p in progress_qs}
    
    # Pagination
    paginator = Paginator(problems, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    # Add progress status to each problem
    for problem in page_obj:
        problem.user_status = user_progress.get(problem.id, 'not_attempted')
    
    context = {
        'page_obj': page_obj,
        'filter_form': filter_form,
        'total_problems': problems.count(),
    }
    
    return render(request, 'practice/problem_list.html', context)


def problem_detail(request, slug):
    """
    Display problem details and code editor
    UPDATED: Now uses slug instead of problem_id
    """
    problem = get_object_or_404(
        Problem.objects.prefetch_related(
            'topics', 'companies', 
            Prefetch('test_cases', queryset=TestCase.objects.filter(is_sample=True)),
            'code_templates'
        ),
        slug=slug,
        is_active=True
    )
    
    # Get user progress
    user_progress = None
    user_submissions = []
    if request.user.is_authenticated:
        user_progress, _ = UserProblemProgress.objects.get_or_create(
            user=request.user,
            problem=problem
        )
        user_submissions = Submission.objects.filter(
            user=request.user,
            problem=problem
        ).order_by('-created_at')[:10]
    
    # Get default code template (prefer Python)
    default_language = request.GET.get('lang', 'python3')
    code_template = problem.code_templates.filter(language=default_language).first()
    if not code_template:
        code_template = problem.code_templates.first()
    
    # Get available languages for this problem
    # available_languages = problem.code_templates.values_list('language', flat=True)
    
    # Get available languages for this problem
    available_languages = [
        (template.language, template.get_language_display()) 
        for template in problem.code_templates.all()
    ]
    
    context = {
        'problem': problem,
        'user_progress': user_progress,
        'user_submissions': user_submissions,
        'code_template': code_template,
        'available_languages': available_languages,
        'sample_test_cases': problem.test_cases.filter(is_sample=True),
    }
    
    return render(request, 'practice/problem_detail.html', context)


@login_required
def run_code(request, slug):
    """
    Run code against sample test cases (AJAX endpoint)
    UPDATED: Now uses slug instead of problem_id
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=400)
    
    problem = get_object_or_404(Problem, slug=slug, is_active=True)
    
    code = request.POST.get('code', '')
    language = request.POST.get('language', 'python3')
    
    if not code:
        return JsonResponse({'error': 'No code provided'}, status=400)

    if not _is_supported_language(problem, language):
        return JsonResponse(
            {'error': f'Unsupported language for this problem: {language}'},
            status=400,
        )
    
    # Get only sample test cases for "Run Code"
    test_cases = problem.test_cases.filter(is_sample=True)
    
    if not test_cases.exists():
        return JsonResponse({'error': 'No sample test cases available'}, status=400)
    
    # Update user progress
    user_progress, _ = UserProblemProgress.objects.get_or_create(
        user=request.user,
        problem=problem
    )
    if user_progress.status == 'not_attempted':
        user_progress.status = 'attempted'
        user_progress.save()
    
    # Execute code against test cases
    results = []
    all_passed = True
    
    for tc in test_cases:
        result = execute_code_jdoodle(code, language, tc.input_data)
        
        if result['error']:
            return JsonResponse({
                'error': result['error'],
                'details': result.get('details', '')
            }, status=503 if result.get('service_error') else 400)
        
        output = result['output']
        expected = tc.expected_output.strip()
        passed = outputs_match(output, expected, problem=problem, test_input=tc.input_data)
        
        if not passed:
            all_passed = False
        
        results.append({
            'input': tc.input_data,
            'expected': expected,
            'output': output,
            'passed': passed,
            'explanation': tc.explanation
        })
    
    return JsonResponse({
        'success': True,
        'all_passed': all_passed,
        'results': results,
        'message': 'All test cases passed!' if all_passed else 'Some test cases failed'
    })


@login_required
def submit_code(request, slug):
    """
    Submit code and run against all test cases (AJAX endpoint)
    UPDATED: Now uses slug instead of problem_id
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'POST required'}, status=400)
    
    problem = get_object_or_404(Problem, slug=slug, is_active=True)
    
    code = request.POST.get('code', '')
    language = request.POST.get('language', 'python3')
    
    if not code:
        return JsonResponse({'error': 'No code provided'}, status=400)

    if not _is_supported_language(problem, language):
        return JsonResponse(
            {'error': f'Unsupported language for this problem: {language}'},
            status=400,
        )
    
    # Get ALL test cases (including hidden ones)
    test_cases = problem.test_cases.all()
    
    if not test_cases.exists():
        return JsonResponse({'error': 'No test cases available'}, status=400)
    
    total_test_cases = test_cases.count()
    passed_count = 0
    max_execution_time = None
    max_memory_used = None
    failed_test_case = None
    status = 'accepted'
    error_message = ''
    started = time.monotonic()

    # Stop at the first failure: later cases can't change the verdict, and each one
    # is a call to the runner (slow, and counted against its daily quota).
    for idx, tc in enumerate(test_cases):
        if time.monotonic() - started > MAX_JUDGE_SECONDS:
            return JsonResponse({'error': SERVICE_ERRORS['unavailable']}, status=503)

        result = execute_code_jdoodle(code, language, tc.input_data)

        if result.get('service_error'):
            # Not the student's fault: record nothing, count no attempt
            return JsonResponse({'error': result['error']}, status=503)

        if result['error']:
            lowered = result['error'].lower()
            if 'compilation' in lowered:
                status = 'compilation_error'
            elif 'timeout' in lowered or 'time limit' in lowered:
                status = 'time_limit_exceeded'
            else:
                status = 'runtime_error'
            error_message = (result.get('details') or result['error']).strip()[:4000]
            break

        execution_time = result.get('execution_time')
        memory_used = result.get('memory_used')
        if execution_time is not None:
            max_execution_time = max(max_execution_time or 0, execution_time)
        if memory_used is not None:
            max_memory_used = max(max_memory_used or 0, memory_used)

        output = result['output']
        expected = tc.expected_output.strip()

        if outputs_match(output, expected, problem=problem, test_input=tc.input_data):
            passed_count += 1
            continue

        status = 'wrong_answer'
        failed_test_case = {
            'test_case_number': idx + 1,
            'input': tc.input_data if tc.is_sample else 'Hidden',
            'expected': expected if tc.is_sample else 'Hidden',
            # A hidden case's output would let the student read out its input
            'output': output if tc.is_sample else 'Hidden',
            'is_sample': tc.is_sample
        }
        break

    accepted = status == 'accepted'
    with transaction.atomic():
        submission = Submission.objects.create(
            problem=problem,
            user=request.user,
            code=code,
            language=language,
            status=status,
            total_test_cases=total_test_cases,
            passed_test_cases=passed_count,
            execution_time=max_execution_time,
            memory_used=max_memory_used,
            error_message=error_message,
        )
        user_progress, _ = UserProblemProgress.objects.get_or_create(user=request.user, problem=problem)
        user_progress.attempts += 1
        if accepted and user_progress.status != 'solved':
            user_progress.status = 'solved'
            user_progress.first_solved = timezone.now()
        elif user_progress.status == 'not_attempted':
            user_progress.status = 'attempted'
        user_progress.save()
        Problem.objects.filter(pk=problem.pk).update(
            total_submissions=F('total_submissions') + 1,
            total_accepted=F('total_accepted') + (1 if accepted else 0),
        )

    # Prepare response
    response_data = {
        'success': True,
        'submission_id': submission.id,
        'status': submission.status,
        'status_display': submission.get_status_display(),
        'passed_test_cases': passed_count,
        'total_test_cases': total_test_cases,
        'accepted': submission.status == 'accepted'
    }
    
    if submission.status == 'accepted':
        response_data['message'] = 'Accepted! All test cases passed!'
    elif submission.status == 'wrong_answer' and failed_test_case:
        response_data['message'] = f'Wrong Answer on test case {failed_test_case["test_case_number"]}'
        response_data['failed_test_case'] = failed_test_case
    elif error_message:
        response_data['message'] = submission.get_status_display()
        response_data['error_message'] = error_message
    
    return JsonResponse(response_data)


def _mock_execute_python(code, stdin):
    script = code
    if _should_wrap_python_function(script):
        script = _strip_type_annotations(script)
        script = _build_python_harness(script, stdin)
        
    with tempfile.NamedTemporaryFile(mode='w', suffix='.py', delete=False, encoding='utf-8') as f:
        f.write(script)
        temp_path = f.name
        
    try:
        start_time = time.time()
        process = subprocess.run(
            [sys.executable, temp_path],
            input=stdin if not _should_wrap_python_function(code) else "",
            capture_output=True,
            text=True,
            timeout=5
        )
        exec_time = time.time() - start_time
        
        if process.returncode != 0:
            error_type = 'Compilation Error' if 'SyntaxError' in process.stderr else 'Runtime Error'
            return {
                'output': '',
                'error': error_type,
                'details': process.stderr
            }
            
        return {
            'output': process.stdout.strip(),
            'error': '',
            'details': '',
            'execution_time': exec_time,
            'memory_used': 0,
        }
    except subprocess.TimeoutExpired:
        return {
            'output': '',
            'error': 'Time Limit Exceeded',
            'details': 'Execution timed out'
        }
    except Exception as e:
        return {
            'output': '',
            'error': 'Runtime Error',
            'details': str(e)
        }
    finally:
        if os.path.exists(temp_path):
            os.remove(temp_path)


def execute_code_jdoodle(code, language, stdin):
    """
    Execute code using JDoodle API
    Returns: {'output': str, 'error': str, 'details': str}
    """
    if getattr(settings, 'USE_MOCK_EXECUTOR', False):
        if language == "python3":
            return _mock_execute_python(code, stdin)
        else:
            return {
                'output': '',
                'error': 'Mock Executor Error',
                'details': f'Mock executor currently only supports python3, requested: {language}'
            }
            
    client_id = getattr(settings, 'JDOODLE_CLIENT_ID', '')
    client_secret = getattr(settings, 'JDOODLE_CLIENT_SECRET', '')
    if not (client_id and client_secret):
        logger.error("JDoodle credentials are not configured")
        return _service_error('not_configured')
    
    script = code
    stdin_value = stdin
    if language == "python3":
        # Strip type annotations for compatibility with JDoodle's older Python.
        script = _strip_type_annotations(code)
        if _should_wrap_python_function(script):
            script = _build_python_harness(script, stdin)
            # Harness consumes prepared stdin embedded in the script.
            stdin_value = ""

    payload = {
        "clientId": client_id,
        "clientSecret": client_secret,
        "script": script,
        "language": language,
        "versionIndex": "0",
        "stdin": stdin_value
    }
    
    try:
        response = requests.post(JD_EXECUTE_URL, json=payload, timeout=15)
    except requests.Timeout:
        return {
            'output': '',
            'error': 'Time Limit Exceeded',
            'details': 'Request timed out after 15 seconds'
        }
    except requests.RequestException:
        logger.exception("JDoodle request failed")
        return _service_error('unavailable')

    if response.status_code != 200:
        logger.error("JDoodle HTTP %s: %s", response.status_code, response.text[:300])
        return _service_error('quota' if response.status_code == 429 else 'unavailable')

    try:
        result = response.json()
    except ValueError:
        logger.error("JDoodle returned a non-JSON body: %s", response.text[:300])
        return _service_error('unavailable', response.text[:500])

    status_code = result.get('statusCode')
    details = (result.get('error', '') or result.get('output', '')).strip()
    details_lower = details.lower()

    # JDoodle returns non-200 status codes for compile/runtime failures.
    if status_code not in (None, 200):
        if status_code == 1 or 'compile' in details_lower:
            error = 'Compilation Error'
        elif 'time limit' in details_lower or 'timeout' in details_lower:
            error = 'Time Limit Exceeded'
        else:
            error = 'Runtime Error'
        return {
            'output': '',
            'error': error,
            'details': details
        }

    if result.get('error'):
        return {
            'output': '',
            'error': 'Runtime Error',
            'details': details
        }

    execution_time = None
    memory_used = None
    try:
        if result.get('cpuTime') is not None:
            execution_time = float(result.get('cpuTime'))
    except (TypeError, ValueError):
        execution_time = None
    try:
        if result.get('memory') is not None:
            memory_used = float(result.get('memory'))
    except (TypeError, ValueError):
        memory_used = None

    output = (result.get('output', '') or '').strip()
    
    return {
        'output': output,
        'error': '',
        'details': '',
        'execution_time': execution_time,
        'memory_used': memory_used,
    }


@login_required
def submission_detail(request, submission_id):
    """
    View details of a specific submission
    """
    submission = get_object_or_404(
        Submission.objects.select_related('problem', 'user'),
        id=submission_id,
        user=request.user
    )
    
    context = {
        'submission': submission,
    }
    
    return render(request, 'practice/submission_detail.html', context)


@login_required
def user_submissions(request):
    """
    List all submissions by the current user
    """
    submissions = Submission.objects.filter(
        user=request.user
    ).select_related('problem').order_by('-created_at')
    
    # Pagination
    paginator = Paginator(submissions, 20)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    context = {
        'page_obj': page_obj,
    }
    
    return render(request, 'practice/user_submissions.html', context)


def editorial_view(request, slug):
    """
    View editorial/solution for a problem
    UPDATED: Now uses slug instead of problem_id
    """
    problem = get_object_or_404(Problem, slug=slug, is_active=True)
    
    try:
        editorial = problem.editorial
    except Editorial.DoesNotExist:
        editorial = None
    
    # Check if user has solved the problem or is staff
    can_view = request.user.is_staff
    if request.user.is_authenticated:
        user_progress = UserProblemProgress.objects.filter(
            user=request.user,
            problem=problem,
            status='solved'
        ).exists()
        can_view = can_view or user_progress
    
    context = {
        'problem': problem,
        'editorial': editorial,
        'can_view': can_view,
    }
    
    return render(request, 'practice/editorial.html', context)


def topic_list(request):
    """
    List all topics with problem counts
    """
    topics = Topic.objects.annotate(
        problem_count=Count('problems', filter=Q(problems__is_active=True))
    ).order_by('name')
    
    context = {
        'topics': topics,
    }
    
    return render(request, 'practice/topic_list.html', context)


def company_list(request):
    """
    List all companies with problem counts
    """
    companies = Company.objects.annotate(
        problem_count=Count('problems', filter=Q(problems__is_active=True))
    ).order_by('name')
    
    context = {
        'companies': companies,
    }
    
    return render(request, 'practice/company_list.html', context)


@login_required
def get_code_template(request, slug):
    """
    AJAX endpoint to get code template for a specific language
    UPDATED: Now uses slug instead of problem_id
    """
    if request.method != 'GET':
        return JsonResponse({'error': 'GET required'}, status=400)
    
    problem = get_object_or_404(Problem, slug=slug, is_active=True)
    language = request.GET.get('language', 'python3')
    
    template = CodeTemplate.objects.filter(
        problem=problem,
        language=language
    ).first()
    
    if not template:
        return JsonResponse({'error': 'Template not found for this language'}, status=404)
    
    return JsonResponse({
        'success': True,
        'template_code': template.template_code,
        'language': template.language
    })

    



@staff_member_required
def admin_activate_problem(request, slug):
    """
    Activate a problem (set is_active to True).
    UPDATED: Now uses slug instead of problem_id
    """
    problem = get_object_or_404(Problem, slug=slug)
    problem.is_active = True
    problem.save()
    
    messages.success(request, f'Problem "{problem.title}" has been activated.')
    return redirect('practice:problem-list')
