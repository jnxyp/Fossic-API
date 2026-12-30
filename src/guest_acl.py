"""Shared, fail-closed guest policy for list snapshots and live ratings."""
from dataclasses import dataclass
from phpserialize import loads
from sqlalchemy import text
from tables import ForumTypeOption, ForumTypeOptionVar


# Exact native empty form only: no PHP deserialization/evaluation, and no attempt
# to interpret arbitrary permission formulas. Any other nonempty value is denied.
_EMPTY_NATIVE_FORMULA = 'a:5:{i:0;s:0:"";i:1;s:0:"";s:7:"message";s:0:"";s:5:"medal";N;s:5:"users";s:0:"";}'


def public_forum(row, guest_access: int) -> bool:
    # Conservative guest ACL: never expose paid/password/formula/group-only content.
    # Parent categories and sub-forum ancestors must pass the same rules.
    if row is None or row['status'] != 1 or row['field_fid'] is None:
        return False
    has_formula = bool(row['formulaperm']) and row['formulaperm'] != _EMPTY_NATIVE_FORMULA
    if row['password'] or has_formula or row['price'] or row['redirect']:
        return False
    return ('7' in row['viewperm'].split('\t')) if row['viewperm'] else guest_access > 0


@dataclass(frozen=True)
class GuestACL:
    forums: dict
    access: int
    visit: bool
    download: bool

    def allows_link(self, thread):
        groups = self.forums[thread.fid]['getattachperm']
        allowed = '7' in groups.split('\t') if groups else self.download
        return allowed and thread.price == 0 and thread.readperm == 0

    def allows(self, fid, readperm, price, special):
        if not self.visit or readperm > self.access or (price > 0 and special == 0):
            return False
        seen = set()
        while fid:
            if fid in seen or len(seen) >= 3:
                return False
            forum = self.forums.get(fid)
            if not public_forum(forum, self.access):
                return False
            if not seen and forum['type'] not in ('forum', 'sub'):
                return False
            seen.add(fid)
            fid = forum['fup']
        return bool(seen)


def enabled_sorts(raw):
    if not raw or len(raw) > 65536:
        return frozenset()
    try:
        bindings = loads(raw.encode('utf-8') if isinstance(raw, str) else raw)
        types = bindings.get(b'types') if isinstance(bindings, dict) else None
        if isinstance(types, dict):
            return frozenset(key for key, name in types.items() if type(key) is int and name)
    except (ValueError, TypeError, OverflowError, RecursionError):
        pass
    return frozenset()


def guest_acl(session):
    # One small forum metadata query, not one query per Mod/ancestor.
    forums = session.execute(text("""
        SELECT f.fid,f.fup,f.type,f.status,ff.fid AS field_fid,
               ff.threadsorts,ff.password,ff.viewperm,ff.formulaperm,ff.price,ff.redirect,ff.getattachperm
        FROM pre_forum_forum f LEFT JOIN pre_forum_forumfield ff ON ff.fid=f.fid
    """)).mappings().all()
    by_fid = {row['fid']: dict(row, sorts=enabled_sorts(row['threadsorts'])) for row in forums}
    access, visit, download = session.execute(text("""
        SELECT gf.readaccess,g.allowvisit,gf.allowgetattach FROM pre_common_usergroup_field gf
        JOIN pre_common_usergroup g ON g.groupid=gf.groupid WHERE gf.groupid=7
    """)).one()
    return GuestACL(by_fid, access, visit > 0, download > 0)


def public_option(option: ForumTypeOption, value: ForumTypeOptionVar, now: int) -> bool:
    if (option.identifier == 'releaseData' or option.expiration) and 0 < value.expiration <= now:
        return False
    if not option.protect:
        return True
    try:
        if len(option.protect) > 4096:
            return False
        protection = loads(option.protect.encode('utf-8'))
        # Conservative public projection: never attempt user-group/verification auth.
        return (isinstance(protection, dict)
                and protection.get(b'status') in (b'0', 0, False)
                and not protection.get(b'usergroup')
                and not protection.get(b'verify'))
    except (ValueError, TypeError, OverflowError, RecursionError):
        return False
