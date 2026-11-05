"""
Tests for Prefect basic-auth handling in checks.check_prefect_recent_flow().
"""

import os
import sys
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import checks


def _fake_response():
    resp = mock.Mock()
    resp.status_code = 200
    resp.json.return_value = [{"name": "daily_summary", "state_name": "Completed"}]
    return resp


def _call_with_auth_string(value):
    with mock.patch.object(checks, "PREFECT_API_AUTH_STRING", value), \
         mock.patch.object(checks.requests, "post", return_value=_fake_response()) as post:
        ok, _ = checks.check_prefect_recent_flow()
    assert ok
    return post.call_args.kwargs["auth"]


def test_auth_tuple_sent_when_set():
    assert _call_with_auth_string("alice:secret") == ("alice", "secret")


def test_password_containing_colon_splits_on_first_colon():
    assert _call_with_auth_string("alice:pa:ss:word") == ("alice", "pa:ss:word")


def test_auth_none_when_unset():
    assert _call_with_auth_string("") is None


def test_auth_none_when_no_colon():
    assert _call_with_auth_string("nocolon") is None
