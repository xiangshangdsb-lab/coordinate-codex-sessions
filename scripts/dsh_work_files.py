"""Use the shared file transaction with the V2 journal naming convention."""

from functools import wraps
import os  # Retained for test and integration users of the original module.

from develop_files import (as_text, baseline_read as _baseline_read, cleanup_one as _cleanup_one,
                           decode, edited, encode, file_prefix, install_one as _install_one,
                           local_name as _local_name, read_bytes, rollback_one as _rollback_one,
                           sha, snapshot as _snapshot, target as _target, transaction_scope,
                           verify_after as _verify_after)


def _v2(function):
    @wraps(function)
    def call(*args, **kwargs):
        sentinel = file_prefix.set(".dsh-")
        try:
            return function(*args, **kwargs)
        finally:
            file_prefix.reset(sentinel)
    return call


local_name = _v2(_local_name)
snapshot = _v2(_snapshot)
baseline_read = _v2(_baseline_read)
target = _v2(_target)
install_one = _v2(_install_one)
rollback_one = _v2(_rollback_one)
verify_after = _v2(_verify_after)
cleanup_one = _v2(_cleanup_one)
