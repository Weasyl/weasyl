from datetime import datetime, timedelta, timezone

import pytest

from weasyl import comment, siteupdate
from weasyl.test import db_utils


# allow database clock to be this far out of sync with Python
_CLOCK_SLACK = timedelta(seconds=2)


@pytest.mark.usefixtures('db', 'cache')
def test_created_at_timestamp_consistency(app):
    userid = db_utils.create_user()

    submitid = db_utils.create_submission(userid)
    charid = db_utils.create_character(userid)
    journalid = db_utils.create_journal(userid)
    updateid = siteupdate.create(userid=userid, title='', content='', wesley=False)

    submit_parentid = db_utils.create_submission_comment(userid, submitid)
    char_parentid = db_utils.create_character_comment(userid, charid)
    journal_parentid = db_utils.create_journal_comment(userid, journalid)
    update_parentid, _ = comment.insert(userid, updateid=updateid, parentid=None, content='foo')
    shout_parentid = db_utils.create_shout(userid, userid)

    submit_form = {'submitid': submitid, 'parentid': submit_parentid}
    char_form = {'charid': charid, 'parentid': char_parentid}
    journal_form = {'journalid': journalid, 'parentid': journal_parentid}
    update_form = {'updateid': updateid, 'parentid': update_parentid}
    shout_form = {'userid': userid, 'parentid': shout_parentid}

    headers = {'Cookie': db_utils.create_session(userid)}

    expect_start = datetime.now(timezone.utc) - _CLOCK_SLACK
    timestamps = [
        datetime.fromisoformat(
            app.post(url, {'format': 'json', 'content': 'foo', **form}, headers=headers)
            .json['createdAt']
        )
        for url, form in [
            ('/submit/comment', submit_form),
            ('/submit/comment', char_form),
            ('/submit/comment', journal_form),
            ('/submit/comment', update_form),
            ('/submit/shout', shout_form),
        ]
    ]
    expect_end = datetime.now(timezone.utc) + _CLOCK_SLACK

    for timestamp in timestamps:
        assert expect_start <= timestamp <= expect_end
