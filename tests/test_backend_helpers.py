import subprocess
import sys

import pytest

from backend.routers.exercises import load_exercise_catalog
from backend.schemas import Exercise
from backend.services.feedback import build_hint_tree
from backend.services.diagnosis import (
    build_csharp_execution_harness,
    build_csharp_test_runner_code,
    build_java_execution_harness,
    build_java_test_runner_code,
    build_execution_harness,
    interpret_execution_result,
    parse_test_result_line,
)


def test_build_java_program_wraps_submission_and_tests():
    result = build_java_execution_harness("public static int answer() { return 42; }", "System.out.println(answer());")

    assert result == (
        "public class Main {\n"
        "public static int answer() { return 42; }\n\n"
        "public static void main(String[] args) {\n"
        "System.out.println(answer());\n"
        "}\n}"
    )


def test_generate_test_code_formats_booleans_and_arrays():
    result = build_java_test_runner_code(
        "count",
        "int",
        [
            {"inputs": [True, [1, 2]], "expected": 3},
            {"inputs": [[]], "expected": 0},
        ],
    )

    assert result == (
        'int result0 = count(true, new int[]{1,2});\n'
        'System.out.println("TEST_RESULT:0|expected=3|actual=" + result0);\n'
        'int result1 = count(new int[]{});\n'
        'System.out.println("TEST_RESULT:1|expected=0|actual=" + result1);'
    )


def test_build_csharp_test_runner_formats_arrays_and_result_output():
    result = build_csharp_test_runner_code(
        "isReady",
        [{"inputs": [150], "expected": "true"}, {"inputs": [[1, 2]], "expected": 3}],
    )

    assert 'isReady(150)' in result
    assert 'isReady(new int[] { 1, 2 })' in result
    assert 'expected=true|actual=" +' in result
    assert "InvariantCulture" in result


def test_build_csharp_execution_harness_wraps_submission():
    result = build_csharp_execution_harness("public static int answer() { return 42; }", "var result = answer();")

    assert "public class Program" in result
    assert "public static void Main(string[] args)" in result
    assert "public static int answer()" in result


def test_parse_test_output_extracts_fields_and_rejects_invalid_lines():
    assert parse_test_result_line("TEST_RESULT:2|expected=7|actual= 8 ") == {
        "index": 2,
        "expected": "7",
        "actual": "8",
    }
    assert parse_test_result_line("not a test result") is None


@pytest.fixture(params=["java", "csharp", "python"])
def diagnosis_exercise(request):
    return Exercise(
        id="answer",
        language=request.param,
        parameters=1,
        description="Return a value.",
        start_method="",
        call_method="answer",
        result_type="int",
        tests=[
            {"inputs": [1], "expected": True},
            {"inputs": [2], "expected": 2.0},
        ],
    )


def test_diagnosis_accepts_complete_results_and_ignores_regular_output(diagnosis_exercise):
    assert interpret_execution_result(
        {
            "status": {"id": 3},
            "stdout": "debug output\nTEST_RESULT:1|expected=2.0|actual=2\n"
            "TEST_RESULT:0|expected=true|actual=True",
        },
        diagnosis_exercise,
    ) == {"status": "correct"}


@pytest.mark.parametrize(
    ("status", "expected_status"),
    [
        (5, "timeout"), (7, "notequiv"), (11, "notequiv"), (12, "notequiv"),
        (13, "error"), (14, "error"), (None, "error"), (0, "error"),
    ],
)
def test_diagnosis_rejects_unsuccessful_execution_even_with_passing_output(
    diagnosis_exercise, status, expected_status
):
    result = interpret_execution_result(
        {
            "status": {"id": status},
            "stdout": "TEST_RESULT:0|expected=true|actual=true",
            "stderr": "execution failed",
        },
        diagnosis_exercise,
    )
    assert result["status"] == expected_status
    assert "execution failed" in result.get("reason", result.get("message", ""))


@pytest.mark.parametrize(
    "stdout",
    [
        "TEST_RESULT:0|expected=true|actual=true",
        "TEST_RESULT:0|expected=true|actual=true\nTEST_RESULT:0|expected=true|actual=true",
        "TEST_RESULT:2|expected=2|actual=2",
    ],
    ids=["missing-result", "duplicate-result", "out-of-range-result"],
)
def test_diagnosis_rejects_incomplete_or_invalid_indices(diagnosis_exercise, stdout):
    result = interpret_execution_result(
        {"status": {"id": 3}, "stdout": stdout}, diagnosis_exercise
    )
    assert result["status"] == "error"
    assert result["message"]


def test_diagnosis_uses_catalog_expected_value(diagnosis_exercise):
    result = interpret_execution_result(
        {"status": {"id": 3}, "stdout": "TEST_RESULT:0|expected=false|actual=false"},
        diagnosis_exercise,
    )
    assert result["status"] == "notequiv"
    assert result["expected"].lower() == "true"
    assert result["actual"] == "false"


@pytest.mark.parametrize(
    ("metadata", "expected_status"),
    [
        ({}, "error"),
        ({"status": None}, "error"),
        ({"status": {"id": 3}, "exit_code": 1}, "notequiv"),
    ],
)
def test_diagnosis_does_not_assume_success(diagnosis_exercise, metadata, expected_status):
    result = interpret_execution_result(
        {
            **metadata,
            "stdout": "TEST_RESULT:0|expected=true|actual=true\n"
            "TEST_RESULT:1|expected=2.0|actual=2",
        },
        diagnosis_exercise,
    )
    assert result["status"] == expected_status


@pytest.mark.parametrize(
    ("code", "error_type"),
    [
        ("def answer(:\n    pass", "SyntaxError"),
        ("def answer(value):\nreturn value", "IndentationError"),
        ("def answer(value):\n\tif value:\n        return value", "TabError"),
    ],
    ids=["syntax-error", "indentation-error", "tab-error"],
)
def test_python_harness_reports_syntax_errors(code, error_type):
    exercise = load_exercise_catalog("python")["0.Oven.py"]
    execution = subprocess.run(
        [sys.executable, "-I", "-c", build_execution_harness(code, exercise)],
        capture_output=True, text=True, timeout=5,
    )
    result = interpret_execution_result(
        {"status": {"id": 3 if execution.returncode == 0 else 11},
         "stdout": execution.stdout, "stderr": execution.stderr},
        exercise,
    )
    assert result["status"] == "compile_error"
    assert error_type in result["message"]


def test_python_harness_partial_runtime_failure_is_not_correct():
    exercise = load_exercise_catalog("python")["0.Oven.py"]
    code = "def is_oven_ready(t):\n    if t == -1: return False\n    raise ValueError('bad')"
    execution = subprocess.run(
        [sys.executable, "-I", "-c", build_execution_harness(code, exercise)],
        capture_output=True, text=True, timeout=5,
    )
    assert execution.returncode != 0
    assert len(execution.stdout.splitlines()) == 1
    result = interpret_execution_result(
        {"status": {"id": 11}, "stdout": execution.stdout, "stderr": execution.stderr},
        exercise,
    )
    assert result["status"] == "notequiv"
    assert "ValueError: bad" in result["reason"]


def test_python_harness_runs_all_catalog_tests():
    for exercise in load_exercise_catalog("python").values():
        execution = subprocess.run(
            [sys.executable, "-I", "-c", build_execution_harness(exercise.start_method, exercise)],
            capture_output=True, text=True, timeout=5,
        )
        assert execution.returncode == 0, execution.stderr
        assert len(execution.stdout.splitlines()) == len(exercise.tests)
        assert interpret_execution_result(
            {"status": {"id": 3}, "stdout": execution.stdout}, exercise
        ) == {"status": "correct"}


def test_build_hint_tree_links_hints_code_and_sibling_suggestions():
    tree = build_hint_tree(
        [
            {
                "title": "Simplify",
                "suggestion": "Use a direct return",
                "reason": "Fewer branches",
                "target_code": "if (x) ...",
                "refactored_code": "return x;",
                "general_hint": "Look at the branches",
                "targeted_hint": "Can you return earlier?",
            },
            {"general_hint": "Review the loop"},
        ]
    )

    root_children = tree["Tree"][2]
    first_hint = root_children[0]["Tree"]
    targeted_hint = first_hint[2][0]["Tree"]
    code_hint = targeted_hint[2][0]["Tree"]
    second_hint = root_children[1]["Tree"]

    assert tree["Tree"][0] == "Suggested Refactorings"
    assert first_hint[:2] == ["Look at the branches", "hint"]
    assert first_hint[3:5] == [1, 4]
    assert first_hint[5]["title"] == "Simplify"
    assert targeted_hint[:2] == ["Can you return earlier?", "hint"]
    assert code_hint[:2] == ["return x;", "code"]
    assert second_hint[:2] == ["Review the loop", "hint"]
    assert second_hint[3] == 4