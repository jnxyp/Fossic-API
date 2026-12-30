"""Pure public projections: no database, storage paths, grants from siblings or ledger writes."""
from pydantic import ValidationError

import log
from models import (GameInfo, GameV2, ModAiDeclaration, ModInfoOriginal, ModInfoReposted,
                    ModInfoTranslated, ModV2, ReferenceCandidate)
from release_data import VERSIONS
from release_observations import display_names
from utils import get_thread_url

logger = log.get_logger(__name__)


def _ai(entry):
    ai = entry['aiDeclaration']
    return ModAiDeclaration.undeclared() if ai['status'] == 'undeclared' else ModAiDeclaration(**ai)


def _urls(tid, entry):
    return [get_thread_url(tid)] + ([entry['sourceUrl']] if 'sourceUrl' in entry else [])


def _version(files):
    versions = {f.data['version'] for f in files}
    return '多版本' if len(versions) > 1 else next(iter(versions), None)


def mod_v1(thread, meta, source, members=None):
    model = {1: ModInfoOriginal, 2: ModInfoReposted, 3: ModInfoTranslated}[thread.sortid]
    if members is None:
        return model(thread_meta=meta, admin_notes={}, **source)
    main = source.entries['main']
    files = source.supported_files('main')
    if not {'name', 'modType', 'description', 'language', 'safeRemoval'} <= main.keys():
        raise ValueError('incomplete v1 fields')
    return model(thread_meta=meta, admin_notes={}, mod_id=main.get('modId', ''),
        mod_name_cn=main['name'], mod_name_en=main.get('nameEn', ''),
        mod_category=main['modType'], mod_short_description=main['description'],
        mod_language=main['language'], mod_game_versions=[VERSIONS[v] for v in main['gameVersions']],
        mod_author_names=display_names(main['authors'], members),
        mod_translator_names=display_names(main.get('translators', []), members),
        mod_safe_remove=main['safeRemoval'], mod_releases=source.mod_main(),
        mod_version=_version(files) or '', mod_allow_direct_download=main['allowDirectDownload'],
        mod_dependency_names=[r.get('refId') or r['text'] for r in main.get('dependencies', [])],
        mod_conflict_names=[r.get('refId') or r['text'] for r in main['conflicts']],
        mod_publish_urls=_urls(thread.tid, main), mod_ai_declaration=_ai(main),
        mod_update_date=(thread.dateline or -1) if not files else -1)


def game_v1(meta, release, members):
    main = release.entries['main']
    return GameInfo(thread_meta=meta, game_publish_urls=_urls(meta.tid, main),
        game_release_name=main.get('name'), game_release_version=_version(release.supported_files('main')),
        game_author_names=display_names(main['authors'], members),
        game_allow_direct_download=main['allowDirectDownload'], game_releases=list(release.game_main()))


def _people(credits, members):
    for person in credits:
        if 'uid' not in person:
            yield person
        else:
            uid = person['uid']
            yield dict(person, username=members.get(uid, f'用户已不可用（UID {uid}）'), available=uid in members)


def _file(file, entry, game):
    data = file.data
    result = dict(aid=file.attachment_id, hidden=data['hidden'], fileVersion=data['version'],
        displayName=data.get('displayName'), notes=data.get('notes'), gameVersions=file.versions,
        fileName=file.file_name, fileSize=file.file_size, uploadedAt=file.uploaded_at,
        downloadCount=file.download_count, downloadUrl=file.download_url if entry['allowDirectDownload'] else None)
    if game:
        result.update(language=data['language'], format=data['format'], purpose=data['purpose'],
                      compatibilities=data['compatibilities'], requiresPackage=data.get('requiresPackage'))
    return result


def _work(thread, entry, files, members, stats, rating, game):
    partitions = []
    for version in entry['gameVersions']:
        group = [f for f in files if version in f.versions]
        if group:
            partitions.append(dict(gameVersion=version, label=VERSIONS[version],
                aids=[f.attachment_id for f in group], fileVersion=_version(group)))
    key = entry['entryKey']
    url = get_thread_url(thread.tid)
    common = dict(tid=thread.tid, entryKey=key, isPrimary=key == 'main', fid=thread.fid,
        title=thread.subject, threadUrl=url, entryUrl=f'{url}#entry-{key}',
        name=entry['name'], nameEn=entry.get('nameEn'), source=entry['source'],
        description=entry.get('description'), notes=entry.get('notes'),
        sourceUrl=entry.get('sourceUrl'), authorization=entry.get('authorization'),
        authors=list(_people(entry['authors'], members)), translators=list(_people(entry['translators'], members)),
        dependencies=entry.get('dependencies'), conflicts=entry.get('conflicts'), aiDeclaration=_ai(entry),
        allowDirectDownload=entry['allowDirectDownload'], updateDate=stats['update_at'],
        indexedAt=stats.get('indexed_at'), gameVersions=[p['gameVersion'] for p in partitions],
        partitions=partitions, files=[_file(f, entry, game) for f in files],
        current_count=stats['current_count'], excluded_count=stats['excluded_count'], total_count=stats['total_count'],
        views=thread.views, replies=thread.replies, rating=rating)
    if game:
        languages = list(dict.fromkeys(f.data['language'] for f in files))
        return GameV2(**common, resourceId=entry['resourceId'], resourceType=entry['resourceType'],
            stability=entry['stability'], installation=entry['installation'], language=', '.join(languages))
    return ModV2(**common, modId=entry['modId'], modType=entry['modType'], language=entry['language'],
        safeRemoval=entry['safeRemoval'], recommendationScore=stats['recommendation_score'], mod_rating=rating)


def _eligible(entry, game):
    # Migration permits gaps that a public v2 work must not invent or inherit.
    required = {'name', 'source', 'translators'}
    required.update(('resourceId', 'resourceType', 'stability', 'installation') if game else
                    ('modId', 'modType', 'language', 'description', 'safeRemoval'))
    if entry.get('source') != 'original':
        required.update(('sourceUrl', 'authorization'))
        if not game:
            required.add('nameEn')
    return required <= entry.keys() and bool(entry['authors'])


def _game_packages(groups):
    # Raw validation already checks environment containment and forbids cycles.
    # A local base may be in a sibling, but disappear after ACL/attachment checks
    # or lose versions in the historical intersection. Never emit dangling aids.
    packages = {f.attachment_id: f for files in groups.values() for f in files}

    def covered(file):
        versions = set(file.versions)
        while file.data['purpose'] in ('patch', 'addon'):
            target = file.data.get('requiresPackage')
            if not target:  # Migration-only patch with no declared base.
                return set()
            if 'aid' not in target:  # Named external package.
                break
            file = packages.get(target['aid'])
            if file is None:
                return set()
            versions.intersection_update(file.versions)
        return versions

    for key, files in groups.items():
        groups[key] = [item for f in files if (item := f.restrict_versions(covered(f)))]


def project_v2(dao, stats, ratings, kind):
    game = kind == 'game'
    works = []
    for tid, release in getattr(dao, 'releases', {}).items():
        groups = {key: release.supported_files(key) for key, entry in release.entries.items()
                  if (tid, key) in stats and _eligible(entry, game)}
        if game:
            _game_packages(groups)
        for key, files in groups.items():
            if not files:
                continue
            entry, row = release.entries[key], stats[tid, key]
            try:
                works.append(_work(dao.threads[tid], entry, files, dao.members, row, ratings.get(tid), game))
            except ValidationError as error:
                dao.isolated.add(tid)
                logger.warning('帖子 %s 作品 %s 已隔离: %s', tid, key, error.errors(include_input=False)[0]['loc'])
    return works


def references(works):
    return [ReferenceCandidate(kind='mod' if isinstance(w, ModV2) else 'game',
        id=w.modId if isinstance(w, ModV2) else w.resourceId, tid=w.tid, entryKey=w.entryKey,
        name=w.name, nameEn=w.nameEn, source=w.source, language=w.language, gameVersions=w.gameVersions)
        for w in works]
