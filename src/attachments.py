"""Batch verification for release files. No source count is trusted on its own."""
from collections import defaultdict
from typing import NamedTuple
from sqlalchemy import func, select as sql_select
from sqlmodel import Session, select, col
from tables import ForumAttachment, ForumThread, ATTACHMENT_DETAILS, POST_TABLES, post_table
from download_stats import MAX_COUNT


class FirstPost(NamedTuple):
    pid: int
    anonymous: bool


def first_posts(session, threads):
    by_shard = defaultdict(list)
    for tid, (fid, shard) in threads.items():
        if type(shard) is int and shard in POST_TABLES:
            by_shard[shard].append(tid)
    posts = {}
    for shard, tids in by_shard.items():
        table = post_table(shard)
        for start in range(0, len(tids), 500):
            c = table.c
            # Never fetch post bodies, including the password itself.
            protected = (func.instr(func.lower(c.message), '[password]') > 0).label('protected')
            query = sql_select(c.tid, c.pid, c.fid, c.invisible, c.status, c.anonymous, protected).where(
                c.tid.in_(tids[start:start+500]), c.first == 1)
            for post in session.execute(query).mappings():
                tid, pid = post['tid'], post['pid']
                valid = (tid not in posts and type(pid) is int and pid > 0
                         and post['protected'] is False and post['fid'] == threads[tid][0] and post['invisible'] == 0
                         and type(post['status']) is int and not post['status'] & 1)
                posts[tid] = FirstPost(pid, post['anonymous'] != 0) if valid else None
    return posts


def populate_attachment_metadata(session: Session, groups, action: str, posts=None) -> None:
    # One group per owner. Multiple compatible versions in one group do not compete.
    groups = list(groups)
    claims = defaultdict(set)
    for index, (tid, releases, _) in enumerate(groups):
        for release in releases:
            claims[tid, release.attachment_id].add(index)
    aids = sorted({aid for tid, aid in claims})
    attachments, threads = {}, {}
    for start in range(0, len(aids), 500):
        statement = (select(ForumAttachment, ForumThread.fid, ForumThread.posttableid)
            .join(ForumThread, col(ForumThread.tid) == col(ForumAttachment.tid))
            .where(col(ForumAttachment.aid).in_(aids[start:start + 500])))
        for attachment, fid, shard in session.exec(statement).all():
            if (len(claims[attachment.tid, attachment.aid]) == 1 and
                    type(attachment.tableid) is int and attachment.tableid in ATTACHMENT_DETAILS):
                attachments[attachment.aid] = attachment
                threads[attachment.tid] = fid, shard
    details = {}
    for shard, table in ATTACHMENT_DETAILS.items():
        shard_aids = sorted(aid for aid, a in attachments.items() if a.tableid == shard)
        for start in range(0, len(shard_aids), 500):
            statement = select(table).where(table.c.aid.in_(shard_aids[start:start + 500]))
            for detail in session.execute(statement).mappings():
                details[detail['aid']] = detail
    if posts is None:
        posts = first_posts(session, threads) if details else {}
    for tid, releases, allowed in groups:
        for release in releases:
            release.download_count = release.file_name = release.file_size = None
            release.download_url = release.uploaded_at = None
            aid = release.attachment_id
            attachment, detail, post = attachments.get(aid), details.get(aid), posts.get(tid)
            pid = post.pid if post else None
            if (not pid or attachment is None or attachment.tid != tid or attachment.pid != pid
                    or detail is None or detail['tid'] != tid or detail['pid'] != pid
                    or detail['isimage'] != 0 or not isinstance(detail['filename'], str)
                    or not detail['filename'].strip() or type(detail['filesize']) is not int
                    or detail['filesize'] < 0 or (attachment.downloads is not None and
                        (type(attachment.downloads) is not int or not 0 <= attachment.downloads <= MAX_COUNT))):
                continue
            release.download_count = attachment.downloads
            release.file_name = detail['filename']
            release.file_size = detail['filesize']
            uploaded_at = detail['dateline']
            release.uploaded_at = uploaded_at if type(uploaded_at) is int and uploaded_at > 0 else None
            if allowed and detail['readperm'] == 0 and detail['price'] == 0:
                release.download_url = ('https://www.fossic.org/forum.php?mod=misc&action='
                                        + action + '&aid=' + str(aid))
