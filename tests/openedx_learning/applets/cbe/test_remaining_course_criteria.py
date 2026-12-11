"""
Tests for get_remaining_course_criteria(), a learner's remaining competency criteria in a course run (#754).

Fixtures live in this directory's conftest.py.
"""
from dataclasses import dataclass
from datetime import datetime

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from opaque_keys.edx.keys import CourseKey
from organizations.models import Organization

from openedx_catalog.models import CourseRun
from openedx_learning import api as learning_api
from openedx_learning.applets.cbe.api import (
    _create_leaf_group,
    get_course_competency_criteria,
    get_remaining_course_criteria,
)
from openedx_learning.applets.cbe.data import RemainingCourseCriteria, RemainingCriterion
from openedx_learning.models import (
    CompetencyCriteriaGroup,
    CompetencyCriterion,
    CompetencyRuleProfile,
    CompetencyTaxonomy,
    MasteryStatus,
    StudentCompetencyCriteriaGroupStatus,
    StudentCompetencyCriterionStatus,
    StudentCompetencyStatus,
)
from openedx_tagging.models import ObjectTag, Tag

from .utils import create_course_level_group, make_course_run, make_leaf_criterion, make_tag, usage_key

pytestmark = pytest.mark.django_db


@dataclass
class PoetryCourse:
    """The ticket's example: "Writing Poetry" criteria D1 and D2 in OR group A, D3 in group B, and E for "Research"."""

    key: CourseKey
    literary_skills: Tag
    writing_poetry: Tag
    research: Tag
    root: CompetencyCriteriaGroup
    course_level: CompetencyCriteriaGroup
    group_a: CompetencyCriteriaGroup
    group_b: CompetencyCriteriaGroup
    d1: CompetencyCriterion
    d2: CompetencyCriterion
    d3: CompetencyCriterion
    e: CompetencyCriterion


def _add_criterion(
    group: CompetencyCriteriaGroup, tag: Tag, course_run: CourseRun, block_id: str, rule_profile: CompetencyRuleProfile,
) -> CompetencyCriterion:
    object_tag = ObjectTag.objects.create(object_id=usage_key(course_run, block_id), taxonomy=tag.taxonomy, tag=tag)
    return CompetencyCriterion.objects.create(group=group, object_tag=object_tag, rule_profile=rule_profile)


@pytest.fixture(name="poetry_course")
def _poetry_course(
    course_run: CourseRun, competency_taxonomy: CompetencyTaxonomy, default_rule_profile: CompetencyRuleProfile,
) -> PoetryCourse:
    """Build the :class:`PoetryCourse` tree in `course_run`."""
    literary_skills = make_tag(competency_taxonomy, "Literary Skills")
    writing_poetry = make_tag(competency_taxonomy, "Writing Poetry", parent=literary_skills)
    make_tag(competency_taxonomy, "Analysis", parent=literary_skills)
    research = make_tag(competency_taxonomy, "Research")
    group_a = _create_leaf_group(writing_poetry, course_run, logic_operator="OR")
    group_b = _create_leaf_group(writing_poetry, course_run)
    course_level = group_a.parent
    assert course_level is not None and course_level.parent is not None
    key = course_run.course_key
    assert key is not None
    return PoetryCourse(
        key=key,
        literary_skills=literary_skills,
        writing_poetry=writing_poetry,
        research=research,
        root=course_level.parent,
        course_level=course_level,
        group_a=group_a,
        group_b=group_b,
        d1=_add_criterion(group_a, writing_poetry, course_run, "d1", default_rule_profile),
        d2=_add_criterion(group_a, writing_poetry, course_run, "d2", default_rule_profile),
        d3=_add_criterion(group_b, writing_poetry, course_run, "d3", default_rule_profile),
        e=make_leaf_criterion(research, course_run, default_rule_profile, "e"),
    )


def _course_key(course_run: CourseRun) -> CourseKey:
    key = course_run.course_key
    assert key is not None
    return key


def _mark(
    user, now: datetime, status: MasteryStatus, node: CompetencyCriterion | CompetencyCriteriaGroup | Tag,
) -> None:
    """Store a learner status row on a criterion, a group or a competency tag."""
    if isinstance(node, CompetencyCriterion):
        StudentCompetencyCriterionStatus.objects.create(
            user=user, criterion=node, status_id=status, created=now, modified=now,
        )
    elif isinstance(node, CompetencyCriteriaGroup):
        StudentCompetencyCriteriaGroupStatus.objects.create(
            user=user, group=node, status_id=status, created=now, modified=now,
        )
    else:
        StudentCompetencyStatus.objects.create(user=user, tag=node, status_id=status, created=now, modified=now)


def _remaining(user, course: PoetryCourse) -> RemainingCourseCriteria:
    return get_remaining_course_criteria(user_id=user.id, course_key=course.key)


def _remaining_ids(user, course: PoetryCourse) -> list[int]:
    return [criterion.criterion_id for criterion in _remaining(user, course).criteria]


def test_public_api_exports_the_function_and_its_result_classes() -> None:
    assert learning_api.get_remaining_course_criteria is get_remaining_course_criteria
    assert learning_api.RemainingCourseCriteria is RemainingCourseCriteria
    assert learning_api.RemainingCriterion is RemainingCriterion


@pytest.mark.parametrize("requested", ["run without criteria", "key without a run"])
def test_course_run_without_criteria_reports_no_criteria(requested: str, course_run: CourseRun, user) -> None:
    key = _course_key(course_run) if requested == "run without criteria" else CourseKey.from_string(
        "course-v1:Org1+Missing+Never"
    )
    result = get_remaining_course_criteria(user_id=user.id, course_key=key)
    assert result == RemainingCourseCriteria(has_criteria=False, criteria=[])


def test_course_run_whose_only_criterion_is_archived_reports_no_criteria(
    course_run: CourseRun, competency_taxonomy: CompetencyTaxonomy, default_rule_profile: CompetencyRuleProfile, user,
) -> None:
    tag = make_tag(competency_taxonomy, "Research")
    criterion = make_leaf_criterion(tag, course_run, default_rule_profile, "s1")
    CompetencyCriterion.objects.filter(pk=criterion.pk).update(archived=True)
    result = get_remaining_course_criteria(user_id=user.id, course_key=_course_key(course_run))
    assert result == RemainingCourseCriteria(has_criteria=False, criteria=[])


def test_course_run_without_criteria_adds_no_query(course_run: CourseRun, user) -> None:
    key = _course_key(course_run)
    assert _query_count(get_remaining_course_criteria, user_id=user.id, course_key=key) == _query_count(
        get_course_competency_criteria, course_key=key
    )


def test_learner_with_no_statuses_gets_every_criterion_in_id_order(
    poetry_course: PoetryCourse, course_run: CourseRun, default_rule_profile: CompetencyRuleProfile, user,
) -> None:
    result = _remaining(user, poetry_course)
    assert result.has_criteria is True
    assert [criterion.criterion_id for criterion in result.criteria] == sorted(
        [poetry_course.d1.id, poetry_course.d2.id, poetry_course.d3.id, poetry_course.e.id]
    )
    assert result.criteria[0] == RemainingCriterion(
        criterion_id=poetry_course.d1.id,
        tag_id=poetry_course.writing_poetry.id,
        competency_name="Writing Poetry",
        object_id=usage_key(course_run, "d1"),
        status=None,
        rule_type=default_rule_profile.rule_type,
        rule_payload=default_rule_profile.rule_payload,
    )


def test_unknown_user_id_gets_every_criterion_with_no_status(poetry_course: PoetryCourse) -> None:
    result = get_remaining_course_criteria(user_id=999_999, course_key=poetry_course.key)
    assert len(result.criteria) == 4
    assert all(criterion.status is None for criterion in result.criteria)


def test_stored_status_is_reported_on_its_criterion_only(poetry_course: PoetryCourse, user, now: datetime) -> None:
    _mark(user, now, MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED, poetry_course.d1)
    statuses = {criterion.criterion_id: criterion.status for criterion in _remaining(user, poetry_course).criteria}
    assert statuses == {
        poetry_course.d1.id: MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED,
        poetry_course.d2.id: None,
        poetry_course.d3.id: None,
        poetry_course.e.id: None,
    }
    reported = next(c for c in _remaining(user, poetry_course).criteria if c.criterion_id == poetry_course.d1.id)
    # Identity, not equality: a MasteryStatus member equals its raw integer.
    assert reported.status is MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED


def test_rule_override_is_reported_as_the_course_criteria_read_reports_it(
    poetry_course: PoetryCourse, user,
) -> None:
    override = {"op": "gte", "value": 0.9, "scale": "percent"}
    CompetencyCriterion.objects.filter(pk=poetry_course.d3.pk).update(
        rule_profile=None, rule_type_override="Grade", rule_payload_override=override,
    )
    course_criterion = next(
        c for c in get_course_competency_criteria(poetry_course.key).criteria if c.id == poetry_course.d3.id
    )
    remaining = next(c for c in _remaining(user, poetry_course).criteria if c.criterion_id == poetry_course.d3.id)
    assert (remaining.rule_type, remaining.rule_payload) == ("Grade", override)
    assert (remaining.rule_type, remaining.rule_payload) == (course_criterion.rule_type, course_criterion.rule_payload)


@pytest.mark.parametrize(
    ("demonstrated", "dropped"),
    [
        ("d1", ["d1"]),
        ("group_a", ["d1", "d2"]),
        ("group_b", ["d3"]),
        ("course_level", ["d1", "d2", "d3"]),
        ("root", ["d1", "d2", "d3"]),
        ("writing_poetry", ["d1", "d2", "d3"]),
        ("literary_skills", ["d1", "d2", "d3"]),
        ("research", ["e"]),
    ],
)
def test_demonstrated_node_drops_the_criteria_it_satisfies(
    demonstrated: str, dropped: list[str], poetry_course: PoetryCourse, user, now: datetime,
) -> None:
    _mark(user, now, MasteryStatus.DEMONSTRATED, getattr(poetry_course, demonstrated))
    expected = sorted(
        getattr(poetry_course, name).id for name in ["d1", "d2", "d3", "e"] if name not in dropped
    )
    assert _remaining_ids(user, poetry_course) == expected


def test_everything_demonstrated_leaves_an_empty_list_in_a_course_that_has_criteria(
    poetry_course: PoetryCourse, user, now: datetime,
) -> None:
    _mark(user, now, MasteryStatus.DEMONSTRATED, poetry_course.root)
    _mark(user, now, MasteryStatus.DEMONSTRATED, poetry_course.research)
    assert _remaining(user, poetry_course) == RemainingCourseCriteria(has_criteria=True, criteria=[])


def test_ancestor_competency_at_any_depth_drops_its_descendants_criteria(
    course_run: CourseRun, competency_taxonomy: CompetencyTaxonomy, default_rule_profile: CompetencyRuleProfile,
    user, now: datetime,
) -> None:
    top = make_tag(competency_taxonomy, "Cognitive Skills")
    middle = make_tag(competency_taxonomy, "Critical Thinking", parent=top)
    bottom = make_tag(competency_taxonomy, "Inference", parent=middle)
    make_leaf_criterion(bottom, course_run, default_rule_profile, "s1")
    _mark(user, now, MasteryStatus.DEMONSTRATED, top)
    result = get_remaining_course_criteria(user_id=user.id, course_key=_course_key(course_run))
    assert result == RemainingCourseCriteria(has_criteria=True, criteria=[])


@pytest.mark.parametrize(
    ("demonstrated", "is_dropped"),
    [("group_a", False), ("course_level", True), ("root", True)],
)
def test_course_level_criterion_follows_only_the_groups_above_it(  # pylint: disable=too-many-positional-arguments
    demonstrated: str, is_dropped: bool, poetry_course: PoetryCourse, course_run: CourseRun,
    default_rule_profile: CompetencyRuleProfile, user, now: datetime,
) -> None:
    on_course_level = _add_criterion(
        poetry_course.course_level, poetry_course.writing_poetry, course_run, "d4", default_rule_profile,
    )
    _mark(user, now, MasteryStatus.DEMONSTRATED, getattr(poetry_course, demonstrated))
    assert (on_course_level.id not in _remaining_ids(user, poetry_course)) is is_dropped


def _mark_group_partially_attempted(course: PoetryCourse, user, now: datetime, **_) -> None:
    _mark(user, now, MasteryStatus.PARTIALLY_ATTEMPTED, course.group_a)


def _mark_criterion_attempted(course: PoetryCourse, user, now: datetime, **_) -> None:
    _mark(user, now, MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED, course.d1)


def _mark_ancestor_partially_attempted(course: PoetryCourse, user, now: datetime, **_) -> None:
    _mark(user, now, MasteryStatus.PARTIALLY_ATTEMPTED, course.literary_skills)


def _mark_another_learner(course: PoetryCourse, _user, now: datetime, *, django_user_model, **_) -> None:
    other = django_user_model.objects.create(username="other")
    _mark(other, now, MasteryStatus.DEMONSTRATED, course.root)
    _mark(other, now, MasteryStatus.DEMONSTRATED, course.research)


def _mark_descendant_competency(
    course: PoetryCourse, user, now: datetime, *, competency_taxonomy: CompetencyTaxonomy, **_,
) -> None:
    sonnets = make_tag(competency_taxonomy, "Sonnets", parent=course.writing_poetry)
    _mark(user, now, MasteryStatus.DEMONSTRATED, sonnets)


def _mark_same_value_in_another_taxonomy(_course: PoetryCourse, user, now: datetime, **_) -> None:
    other_taxonomy = CompetencyTaxonomy.objects.create(name="Accounting", export_id="accounting-v1")
    literary = make_tag(other_taxonomy, "Literary Skills")
    _mark(user, now, MasteryStatus.DEMONSTRATED, literary)
    _mark(user, now, MasteryStatus.DEMONSTRATED, make_tag(other_taxonomy, "Writing Poetry", parent=literary))


def _mark_sibling_with_a_prefix_value(
    course: PoetryCourse, user, now: datetime, *, competency_taxonomy: CompetencyTaxonomy, **_,
) -> None:
    sibling = make_tag(competency_taxonomy, "Writing", parent=course.literary_skills)
    _mark(user, now, MasteryStatus.DEMONSTRATED, sibling)


def _mark_other_course_runs_course_level_group(
    course: PoetryCourse, user, now: datetime, *, organization: Organization, **_,
) -> None:
    """The other run's group shares this run's root group, whose status is the one that spans course runs."""
    other_run = make_course_run(organization, "Poetry200", "Fall2026")
    other_group = create_course_level_group(course.writing_poetry, other_run, course.root)
    _mark(user, now, MasteryStatus.DEMONSTRATED, other_group)


@pytest.mark.parametrize(
    "mark",
    [
        _mark_group_partially_attempted,
        _mark_criterion_attempted,
        _mark_ancestor_partially_attempted,
        _mark_another_learner,
        _mark_descendant_competency,
        _mark_same_value_in_another_taxonomy,
        _mark_sibling_with_a_prefix_value,
        _mark_other_course_runs_course_level_group,
    ],
)
def test_statuses_that_satisfy_nothing_drop_nothing(  # pylint: disable=too-many-positional-arguments
    mark, poetry_course: PoetryCourse, organization: Organization, competency_taxonomy: CompetencyTaxonomy,
    user, now: datetime, django_user_model,
) -> None:
    mark(
        poetry_course, user, now,
        organization=organization, competency_taxonomy=competency_taxonomy, django_user_model=django_user_model,
    )
    assert _remaining_ids(user, poetry_course) == sorted(
        [poetry_course.d1.id, poetry_course.d2.id, poetry_course.d3.id, poetry_course.e.id]
    )


def _query_count(function, **kwargs) -> int:
    with CaptureQueriesContext(connection) as queries:
        function(**kwargs)
    return len(queries)


def test_read_adds_three_queries_to_the_course_criteria_read(poetry_course: PoetryCourse, user) -> None:
    base = _query_count(get_course_competency_criteria, course_key=poetry_course.key)
    assert _query_count(get_remaining_course_criteria, user_id=user.id, course_key=poetry_course.key) == base + 3


def test_query_count_is_the_same_for_many_criteria_as_for_few(
    poetry_course: PoetryCourse, course_run: CourseRun, default_rule_profile: CompetencyRuleProfile,
    user, now: datetime,
) -> None:
    few = _query_count(get_remaining_course_criteria, user_id=user.id, course_key=poetry_course.key)
    for number in range(25):
        extra = _add_criterion(
            poetry_course.group_b, poetry_course.writing_poetry, course_run, f"x{number}", default_rule_profile,
        )
        _mark(user, now, MasteryStatus.ATTEMPTED_NOT_DEMONSTRATED, extra)
    assert _query_count(get_remaining_course_criteria, user_id=user.id, course_key=poetry_course.key) == few


def test_query_count_is_the_same_for_a_deeper_taxonomy(
    organization: Organization, competency_taxonomy: CompetencyTaxonomy, default_rule_profile: CompetencyRuleProfile,
    user,
) -> None:
    shallow_run = make_course_run(organization, "Shallow100", "Fall2026")
    deep_run = make_course_run(organization, "Deep100", "Fall2026")
    top = make_tag(competency_taxonomy, "Cognitive Skills")
    middle = make_tag(competency_taxonomy, "Critical Thinking", parent=top)
    bottom = make_tag(competency_taxonomy, "Inference", parent=middle)
    make_leaf_criterion(top, shallow_run, default_rule_profile, "s1")
    make_leaf_criterion(bottom, deep_run, default_rule_profile, "s1")
    shallow = _query_count(get_remaining_course_criteria, user_id=user.id, course_key=_course_key(shallow_run))
    deep = _query_count(get_remaining_course_criteria, user_id=user.id, course_key=_course_key(deep_run))
    assert shallow == deep
