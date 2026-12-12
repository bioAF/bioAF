"""Pydantic schema sanity checks for the Phase 13 surfaces.

The Naming Profile schemas were rewritten in 2026-06 (see
local/Naming Profiles/redesign-plan.md). This file now exercises the new
shape; the closed-enum field-name tests it used to carry are gone with the
feature they tested. Only the decisions the schemas make are here (validators, blank and empty
rejections, the field-type enum, defaults); accepting a valid payload is proven through the API
(test_naming_profile_api.py, test_ingest_api.py).
"""

import pytest
from pydantic import ValidationError

from app.schemas.ingest import (
    BulkReassignRequest,
    IngestSimulateRequest,
)
from app.schemas.naming_profile import (
    NamingProfileCreate,
    NamingProfileTestRequest,
    SegmentDefinition,
)


def _number_segment(**overrides) -> SegmentDefinition:
    defaults = {
        "position": 0,
        "identifier": "SMP",
        "field_name": "SampleID",
        "field_type": "number",
        "padding": 2,
        "date_format": None,
        "is_system_chip": False,
    }
    defaults.update(overrides)
    return SegmentDefinition(**defaults)


class TestSegmentDefinition:
    def test_invalid_field_type_value(self):
        with pytest.raises(ValidationError):
            SegmentDefinition(
                position=0,
                identifier="SMP",
                field_name="SampleID",
                field_type="not_a_real_type",  # type: ignore[arg-type]
            )

    def test_negative_position(self):
        with pytest.raises(ValidationError):
            _number_segment(position=-1)


class TestNamingProfileCreate:
    def test_a_profile_without_options_gets_the_defaults(self):
        profile = NamingProfileCreate(name="Test Profile", segments=[_number_segment()])
        assert profile.delimiter == "_"
        assert profile.strip_extension is True
        assert profile.experiment_template_id is None

    def test_empty_name_rejected(self):
        with pytest.raises(ValidationError):
            NamingProfileCreate(name="   ", segments=[_number_segment()])

    def test_empty_segments_rejected(self):
        with pytest.raises(ValidationError):
            NamingProfileCreate(name="Test", segments=[])

    def test_missing_required_fields(self):
        with pytest.raises(ValidationError):
            NamingProfileCreate(name="Test")  # type: ignore[call-arg]


class TestNamingProfileTestRequest:
    def test_empty_filenames_rejected(self):
        with pytest.raises(ValidationError):
            NamingProfileTestRequest(filenames=[], segments=[_number_segment()])

    def test_empty_segments_rejected(self):
        with pytest.raises(ValidationError):
            NamingProfileTestRequest(filenames=["a.txt"], segments=[])


class TestIngestSimulateRequest:
    def test_empty_filename_rejected(self):
        with pytest.raises(ValidationError):
            IngestSimulateRequest(filename="   ")


class TestBulkReassignRequest:
    def test_empty_file_ids_rejected(self):
        with pytest.raises(ValidationError):
            BulkReassignRequest(file_ids=[])
