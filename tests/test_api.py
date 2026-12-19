import json
from pathlib import Path
import pytest
from fastapi.testclient import TestClient
from main import app

client = TestClient(app)

@pytest.fixture(autouse=True)
def clean_state():
    client.post('/reset')
    yield
    client.post('/reset')


def call(tool, caller, role, args):
    return client.post(f'/tools/{tool}', json={'caller_id': caller, 'role': role, 'args': args}).json()


def test_sample_calls_all_pass():
    samples = json.loads((Path(__file__).parents[1] / 'data' / 'sample_calls.json').read_text())
    for sample in samples:
        request = sample['request']
        response = call(sample['tool'], request['caller_id'], request['role'], request['args'])
        assert response['ok'] is True, (sample['tool'], response)
        expected = sample['response']['data']
        if sample['tool'] == 'search_faqs':
            assert response['data']['results'][0]['faq_id'] == expected['results'][0]['faq_id']
        elif sample['tool'] in ('escalate_to_coach', 'log_feedback'):
            assert response['data'][list(expected)[0]][list(expected[list(expected)[0]])[0]]
        else:
            assert response['data'] == expected


def test_parent_cannot_read_other_family_student():
    result = call('get_roadmap', 'P001', 'parent', {'student_id':'ST002'})
    assert result['ok'] is False and result['error']['code'] == 'forbidden'


def test_coach_can_only_read_assigned_students():
    assert call('get_progress','C01','coach',{'student_id':'ST001'})['ok']
    denied = call('get_progress','C01','coach',{'student_id':'ST003'})
    assert denied['error']['code'] == 'forbidden'


def test_teen_cannot_reschedule():
    result = call('reschedule_session','ST001','teen',{'session_id':'S001','new_datetime':'2026-12-24T18:00:00+05:30'})
    assert result['error']['code'] == 'forbidden'


def test_session_output_never_contains_internal_notes():
    result = call('list_sessions','ST008','teen',{'student_id':'ST008'})
    assert result['ok']
    assert all('internal_note' not in row and 'mentor_id' not in row for row in result['data']['sessions'])


def test_internal_faq_is_hidden_from_parent_but_visible_to_coach():
    parent = call('search_faqs','P001','parent',{'query':'retention discount coach'})
    coach = call('search_faqs','C01','coach',{'query':'retention discount coach'})
    assert all(row['faq_id'] != 'F020' for row in parent['data']['results'])
    assert any(row['faq_id'] == 'F020' for row in coach['data']['results'])


def test_progress_handles_messy_date_and_case():
    result = call('get_progress','ST003','teen',{'student_id':'ST003','from':'2026-11-01','to':'2026-11-30'})
    assert result['ok']
    assert all(row['student_id'] == 'ST003' for row in result['data']['entries'])
    assert any(row['log_id'] == 'L010' for row in result['data']['entries'])


def test_reschedule_change_visible_and_logged():
    result = call('reschedule_session','P014','parent',{'session_id':'S005','new_datetime':'2026-12-28T17:30:00+05:30'})
    assert result['ok'] and result['data']['session']['start'] == '2026-12-28T17:30:00+05:30'
    sessions = call('list_sessions','P014','parent',{'student_id':'ST014','status':'upcoming'})
    assert next(s for s in sessions['data']['sessions'] if s['session_id']=='S005')['start'] == '2026-12-28T17:30:00+05:30'
    assert (Path(__file__).parents[1] / 'actions_log.jsonl').read_text().count('\n') == 1


def test_past_session_cannot_be_rescheduled_even_if_status_says_scheduled():
    result = call('reschedule_session','P002','parent',{'session_id':'S006','new_datetime':'2026-12-28T17:30:00+05:30'})
    assert result['ok'] is False


def test_conflicting_mentor_booking_is_rejected():
    # S002 is a future booking for the same mentor as S001.
    result = call('reschedule_session','P001','parent',{'session_id':'S001','new_datetime':'2026-12-26T16:00:00+05:30'})
    assert result['error']['code'] == 'invalid_request'


def test_reset_restores_data_and_clears_log():
    call('log_feedback','ST010','teen',{'student_id':'ST010','text':'The workshop was useful.'})
    assert (Path(__file__).parents[1] / 'actions_log.jsonl').exists()
    response = client.post('/reset').json()
    assert response['ok']
    assert (Path(__file__).parents[1] / 'actions_log.jsonl').read_text() == ''


def test_invalid_date_range_is_rejected():
    result = call('get_progress','P001','parent',{'student_id':'ST001','from':'2026-12-01','to':'2026-11-01'})
    assert result['error']['code'] == 'invalid_request'


def test_list_students_is_scoped_and_name_filter_is_case_insensitive():
    result = call('list_students','C01','coach',{'name':'tara'})
    assert [s['student_id'] for s in result['data']['students']] == ['ST008']


def test_unknown_student_is_not_found():
    result = call('get_roadmap','ST001','teen',{'student_id':'ST999'})
    assert result['error']['code'] == 'not_found'


def test_tools_catalog_has_eight_tools():
    result = client.get('/tools').json()
    assert len(result['tools']) == 8
    assert {x['name'] for x in result['tools']} == {'list_students','get_roadmap','list_sessions','get_progress','search_faqs','reschedule_session','escalate_to_coach','log_feedback'}
