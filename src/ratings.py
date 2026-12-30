"""Read only persisted PHP results. No rating formula, weights or voter data here."""
from decimal import Decimal
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlmodel import Session
from config import CONFIG
from guest_acl import guest_acl


class RatingSummary(BaseModel):
    score: float | None = Field(ge=0, le=5)
    rating_count: int = Field(ge=0)


class RatingUnavailable(RuntimeError):
    pass


def _validate_tids(tids: list[int], maximum: int | None = None) -> None:
    if (maximum is not None and (not tids or len(tids) > maximum)) or any(
            type(tid) is not int or tid < 1 or tid > 4294967295 for tid in tids):
        raise ValueError('Require positive uint32 thread IDs within the batch limit')


def read_ratings(session: Session, tids: list[int]) -> dict[int, dict]:
    """Live HTTP batch remains capped at 100 and reevaluates guest access each call."""
    _validate_tids(tids, maximum=100)
    return _read_ratings(session, tids)


def read_rating_snapshot(session: Session, tids: list[int], acl=None) -> dict[int, dict]:
    """Internal full-list refresh: bounded ID chunks, shared ACL metadata, no N+1."""
    _validate_tids(tids)
    return _read_ratings(session, tids, acl)


def _read_ratings(session: Session, tids: list[int], acl=None) -> dict[int, dict]:
    unique_tids = list(dict.fromkeys(tids))
    if not unique_tids:
        return {}
    # Fixed identifiers and bound IDs only; metadata is read once per full refresh.
    statement = text("""
        SELECT t.tid,t.fid,t.readperm,t.price,t.special,
               s.tid AS summary_tid,s.rating_count,s.display_score,s.algorithm_version
        FROM pre_forum_thread t LEFT JOIN pre_forum_modrating_summary s ON s.tid=t.tid
        WHERE t.tid IN :tids AND t.displayorder>=0 AND t.sortid IN (1,2,3)
          AND t.fid IN :fids
    """).bindparams(bindparam('tids', expanding=True), bindparam('fids', expanding=True))
    fids = sorted(CONFIG['fossic']['mod_fids'] | CONFIG['fossic']['modding_fids'])
    threads = []
    for offset in range(0, len(unique_tids), 100):
        threads.extend(session.execute(statement,
            {'tids': unique_tids[offset:offset + 100], 'fids': fids}).mappings().all())
    acl = acl or guest_acl(session)
    result = {}
    for thread in threads:
        if not acl.allows(thread['fid'], thread['readperm'], thread['price'], thread['special']):
            continue
        if thread['summary_tid'] is None:
            # Later-converted Mods may have legacy recommendations but no summary.
            # Missing rows mean unrated; this read path never seeds or counts old votes.
            data = {'score': None, 'rating_count': 0}
        else:
            count, score = thread['rating_count'], thread['display_score']
            numeric_score = None if score is None else Decimal(str(score))
            if (thread['algorithm_version'] != 2 or type(count) is not int or count < 0
                    or (count < 10 and score is not None) or (count >= 10 and score is None)
                    or (numeric_score is not None and (not numeric_score.is_finite()
                        or not Decimal(0) <= numeric_score <= Decimal(5)))):
                raise RatingUnavailable('Invalid persisted summary')
            data = {'score': None if score is None else float(score), 'rating_count': int(count)}
        result[thread['tid']] = data
    return result
