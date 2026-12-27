"""Malformed inputs for runtimes with different native JSON stack budgets."""
import json


def invalid_arrays(shape_error):
    # Some decoders accept the historical 10,000-level array. It is still
    # invalid at these entry points. Exercise both the decoder and the schema.
    sample = "[" * 10_000 + "null" + "]" * 10_000
    try:
        json.loads(sample)
    except RecursionError:
        expected = "nested too deeply"
    else:
        expected = shape_error
    yield sample, expected
    yield "[]", shape_error
    # Keep the real decoder failure below the 256 KiB response transport cap.
    yield "[" * 120_000 + "null" + "]" * 120_000, "nested too deeply"
