"""Tests for scan_unsafe_apis.py — thread-unsafe API detection."""

import unittest

from helpers import TempExtension, import_script

ua = import_script("scan_unsafe_apis")


API_WITHOUT_GIL = """\
#include <Python.h>

static PyObject *
bad_func(PyObject *self, PyObject *args)
{
    Py_BEGIN_ALLOW_THREADS
    PyObject *obj = PyLong_FromLong(42);
    Py_END_ALLOW_THREADS
    return obj;
}
"""

SAFE_GIL_RELEASED = """\
#include <Python.h>
#include <unistd.h>

static PyObject *
good_func(PyObject *self, PyObject *args)
{
    int result;
    Py_BEGIN_ALLOW_THREADS
    result = sleep(1);
    Py_END_ALLOW_THREADS
    return PyLong_FromLong(result);
}
"""

BORROWED_REF = """\
#include <Python.h>

static PyObject *
borrowed_func(PyObject *self, PyObject *args)
{
    PyObject *dict = PyDict_New();
    PyDict_SetItemString(dict, "key", Py_None);

    PyObject *item = PyDict_GetItem(dict, PyUnicode_FromString("key"));
    /* No Py_INCREF — borrowed ref is unprotected */
    PyObject *result = PyObject_Str(item);
    Py_DECREF(dict);
    return result;
}
"""

BORROWED_REF_PROTECTED = """\
#include <Python.h>

static PyObject *
protected_func(PyObject *self, PyObject *args)
{
    PyObject *dict = PyDict_New();
    PyObject *item = PyDict_GetItem(dict, PyUnicode_FromString("key"));
    Py_XINCREF(item);
    /* item is now protected */
    PyObject *result = PyObject_Str(item);
    Py_XDECREF(item);
    Py_DECREF(dict);
    return result;
}
"""

GILSTATE_USAGE = """\
#include <Python.h>

static void
callback_func(void *data)
{
    PyGILState_STATE gstate = PyGILState_Ensure();
    PyObject *result = PyLong_FromLong(42);
    Py_XDECREF(result);
    PyGILState_Release(gstate);
}
"""

CONTAINER_MUTATION_GLOBAL = """\
#include <Python.h>

static PyObject *cache = NULL;

static PyObject *
add_to_cache(PyObject *self, PyObject *args)
{
    PyObject *item;
    if (!PyArg_ParseTuple(args, "O", &item))
        return NULL;
    PyList_Append(cache, item);
    Py_RETURN_NONE;
}
"""

DEPRECATED_API = """\
#include <Python.h>

static PyObject *
old_error_handling(PyObject *self, PyObject *args)
{
    PyObject *type, *value, *tb;
    PyErr_Fetch(&type, &value, &tb);
    if (type != NULL) {
        PyErr_Restore(type, value, tb);
    }
    Py_RETURN_NONE;
}
"""

CLEAN_EXTENSION = """\
#include <Python.h>

static PyObject *
simple_func(PyObject *self, PyObject *args)
{
    return PyUnicode_FromString("hello");
}
"""

DICT_ITERATION_UNPROTECTED = """\
#include <Python.h>

static PyObject *
walk_dict(PyObject *self, PyObject *dict)
{
    PyObject *key, *value;
    Py_ssize_t pos = 0;
    while (PyDict_Next(dict, &pos, &key, &value)) {
        if (PyObject_IsTrue(value) < 0)
            return NULL;
    }
    Py_RETURN_NONE;
}
"""

DICT_ITERATION_INCREF_ONLY = """\
#include <Python.h>

static PyObject *
walk_dict_increfing(PyObject *self, PyObject *dict)
{
    PyObject *key, *value;
    Py_ssize_t pos = 0;
    while (PyDict_Next(dict, &pos, &key, &value)) {
        Py_INCREF(value);
        Py_DECREF(value);
    }
    Py_RETURN_NONE;
}
"""

DICT_ITERATION_PROTECTED = """\
#include <Python.h>

static PyObject *
walk_dict_locked(PyObject *self, PyObject *dict)
{
    PyObject *key, *value;
    Py_ssize_t pos = 0;
    Py_BEGIN_CRITICAL_SECTION(dict);
    while (PyDict_Next(dict, &pos, &key, &value)) {
        if (PyObject_IsTrue(value) < 0)
            break;
    }
    Py_END_CRITICAL_SECTION();
    Py_RETURN_NONE;
}
"""

DICT_ITERATION_COMMENT_ONLY = """\
#include <Python.h>

static PyObject *
walk_dict_todo(PyObject *self, PyObject *dict)
{
    PyObject *key, *value;
    Py_ssize_t pos = 0;
    /* TODO: wrap this in Py_BEGIN_CRITICAL_SECTION / Py_END_CRITICAL_SECTION */
    while (PyDict_Next(dict, &pos, &key, &value)) {
        Py_INCREF(value);
        Py_DECREF(value);
    }
    Py_RETURN_NONE;
}
"""

DICT_ITERATION_NESTED_PROTECTED = """\
#include <Python.h>

static PyObject *
walk_dict_nested(PyObject *self, PyObject *outer, PyObject *inner)
{
    PyObject *key, *value;
    Py_ssize_t pos = 0;
    Py_BEGIN_CRITICAL_SECTION(outer);
    Py_BEGIN_CRITICAL_SECTION(inner);
    Py_END_CRITICAL_SECTION();
    while (PyDict_Next(outer, &pos, &key, &value)) {
        Py_INCREF(value);
        Py_DECREF(value);
    }
    Py_END_CRITICAL_SECTION();
    Py_RETURN_NONE;
}
"""


class TestScanUnsafeApis(unittest.TestCase):
    """Test thread-unsafe API detection."""

    def test_api_without_gil_detected(self):
        """Python API call in GIL-released region is detected."""
        with TempExtension({"bad.c": API_WITHOUT_GIL}) as root:
            result = ua.analyze(str(root))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("unsafe_api_without_gil", types)
            finding = next(
                f for f in result["findings"] if f["type"] == "unsafe_api_without_gil"
            )
            self.assertEqual(finding["severity"], "CRITICAL")
            self.assertEqual(finding["api_call"], "PyLong_FromLong")

    def test_safe_gil_released_not_flagged(self):
        """Pure C calls in GIL-released region are not flagged."""
        with TempExtension({"good.c": SAFE_GIL_RELEASED}) as root:
            result = ua.analyze(str(root))
            unsafe = [
                f for f in result["findings"] if f["type"] == "unsafe_api_without_gil"
            ]
            self.assertEqual(len(unsafe), 0)

    def test_borrowed_ref_detected(self):
        """Borrowed reference without Py_INCREF is detected."""
        with TempExtension({"borrowed.c": BORROWED_REF}) as root:
            result = ua.analyze(str(root))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("borrowed_ref_unprotected", types)

    def test_borrowed_ref_protected_not_flagged(self):
        """Borrowed reference with Py_XINCREF is not flagged."""
        with TempExtension({"protected.c": BORROWED_REF_PROTECTED}) as root:
            result = ua.analyze(str(root))
            unprotected = [
                f for f in result["findings"] if f["type"] == "borrowed_ref_unprotected"
            ]
            self.assertEqual(len(unprotected), 0)

    def test_gilstate_detected(self):
        """PyGILState_Ensure/Release usage is detected."""
        with TempExtension({"gilstate.c": GILSTATE_USAGE}) as root:
            result = ua.analyze(str(root))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("gilstate_noop", types)

    def test_container_mutation_global(self):
        """Container mutation on global PyObject* is detected."""
        with TempExtension({"mutate.c": CONTAINER_MUTATION_GLOBAL}) as root:
            result = ua.analyze(str(root))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("container_mutation_unprotected", types)

    def test_deprecated_api_detected(self):
        """Deprecated thread-unsafe APIs are detected."""
        with TempExtension({"deprecated.c": DEPRECATED_API}) as root:
            result = ua.analyze(str(root))
            types = [f["type"] for f in result["findings"]]
            self.assertIn("deprecated_thread_api", types)
            dep_findings = [
                f for f in result["findings"] if f["type"] == "deprecated_thread_api"
            ]
            api_calls = {f["api_call"] for f in dep_findings}
            self.assertIn("PyErr_Fetch", api_calls)

    def test_clean_extension_no_findings(self):
        """Clean extension produces no unsafe API findings."""
        with TempExtension({"clean.c": CLEAN_EXTENSION}) as root:
            result = ua.analyze(str(root))
            self.assertEqual(len(result["findings"]), 0)

    def test_output_envelope(self):
        """Output has the standard JSON envelope."""
        with TempExtension({"bad.c": API_WITHOUT_GIL}) as root:
            result = ua.analyze(str(root))
            self.assertIn("project_root", result)
            self.assertIn("scan_root", result)
            self.assertIn("files_analyzed", result)
            self.assertIn("functions_analyzed", result)
            self.assertIn("findings", result)
            self.assertIn("summary", result)
            self.assertIn("skipped_files", result)
            # Scanner actually processed input (silent-failure guard).
            self.assertGreater(result["files_analyzed"], 0)
            self.assertGreater(result["functions_analyzed"], 0)

    def test_dict_iteration_unprotected_detected(self):
        """PyDict_Next() outside a critical section is detected."""
        with TempExtension({"walk.c": DICT_ITERATION_UNPROTECTED}) as root:
            result = ua.analyze(str(root))
            cs = [
                f
                for f in result["findings"]
                if f["type"] == "critical_section_required"
            ]
            self.assertEqual(len(cs), 1)
            self.assertEqual(cs[0]["api_call"], "PyDict_Next")
            self.assertEqual(cs[0]["severity"], "HIGH")
            self.assertEqual(cs[0]["function"], "walk_dict")

    def test_dict_iteration_incref_is_not_protection(self):
        """Py_INCREF on the borrowed value does not make the walk safe."""
        with TempExtension({"incref.c": DICT_ITERATION_INCREF_ONLY}) as root:
            result = ua.analyze(str(root))
            cs = [
                f
                for f in result["findings"]
                if f["type"] == "critical_section_required"
            ]
            self.assertEqual(len(cs), 1)

    def test_dict_iteration_in_critical_section_not_flagged(self):
        """PyDict_Next() inside Py_BEGIN_CRITICAL_SECTION is not flagged."""
        with TempExtension({"locked.c": DICT_ITERATION_PROTECTED}) as root:
            result = ua.analyze(str(root))
            cs = [
                f
                for f in result["findings"]
                if f["type"] == "critical_section_required"
            ]
            self.assertEqual(len(cs), 0)

    def test_critical_section_name_in_comment_is_not_protection(self):
        """A comment documenting the missing lock must not silence the finding."""
        with TempExtension({"comment.c": DICT_ITERATION_COMMENT_ONLY}) as root:
            result = ua.analyze(str(root))
            cs = [
                f
                for f in result["findings"]
                if f["type"] == "critical_section_required"
            ]
            self.assertEqual(len(cs), 1)

    def test_nested_critical_section_keeps_outer_region_open(self):
        """Closing an inner region must not truncate the outer region."""
        with TempExtension({"nested.c": DICT_ITERATION_NESTED_PROTECTED}) as root:
            result = ua.analyze(str(root))
            cs = [
                f
                for f in result["findings"]
                if f["type"] == "critical_section_required"
            ]
            self.assertEqual(len(cs), 0)


if __name__ == "__main__":
    unittest.main()
