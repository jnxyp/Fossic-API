import json
from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import Session
from db import get_session
from ratings import read_ratings, RatingUnavailable, RatingSummary
from fastapi.responses import Response

from cache import snapshot_cache
from models import ModInfoTypes, GameInfo, ModV2, GameV2, ReferenceCandidate

router = APIRouter()


def cached_response(section: str, name: str) -> Response:
    return Response(content=snapshot_cache.get_response(section, name), media_type='application/json')


@router.get("/mods", response_model=list[ModInfoTypes])
async def get_all_mods(include_modding: bool = False) -> Response:
    return cached_response('mods', 'mods_all' if include_modding else 'mods')


@router.get("/meta/game_versions", response_model=list[str])
async def get_game_versions() -> Response:
    return cached_response('mods', 'game_versions')


@router.get("/meta/mod_languages", response_model=dict[str, str])
async def get_mod_languages() -> Response:
    return cached_response('mods', 'mod_languages')


@router.get("/meta/mod_categories", response_model=dict[str, str])
async def get_mod_categories() -> Response:
    return cached_response('mods', 'mod_categories')


@router.get('/games', response_model=list[GameInfo])
async def get_all_games() -> Response:
    return cached_response('games', 'games')


@router.get('/v2/mods', response_model=list[ModV2], summary='公开 Mod 作品，按 (tid, entryKey) 展开')
async def get_mods_v2(include_modding: bool = False) -> Response:
    """默认仅正式索引。按规范游戏版本键分区，文件含折叠项，评分和浏览量为整帖口径。"""
    return cached_response('mods', 'v2_mods_all' if include_modding else 'v2_mods')


@router.get('/v2/games', response_model=list[GameV2], summary='公开游戏资源及补丁')
async def get_games_v2() -> Response:
    """完整包与补丁独立展示。每个 aid 只出现一次，版本与平台须按同一个 compatibilities 元素匹配。"""
    return cached_response('games', 'v2_games')


@router.get('/v2/references', response_model=list[ReferenceCandidate], summary='公开 Mod 的 modId 补全候选')
async def get_references() -> Response:
    """含公开 Modding。按 id 区分大小写匹配，唯一时定位，多帖时列出候选；不匹配手填名称。"""
    return Response(content=snapshot_cache.get_references(), media_type='application/json')


# Synchronous routes run DB work off the event loop. Bounded bulk avoids N+1 reads.
# No shared HTTP cache: changes to guest permissions take effect on the next request.
def rating_response(session: Session, tids: list[int]) -> dict:
    try:
        return read_ratings(session, tids)
    except (SQLAlchemyError, RatingUnavailable):
        raise HTTPException(status_code=503, detail='Ratings temporarily unavailable',
                            headers={'Cache-Control': 'no-store'}) from None


@router.get('/mods/ratings', response_model=dict[int, RatingSummary])
def get_mod_ratings(tid: list[int] = Query(min_length=1, max_length=100),
                    session: Session = Depends(get_session)) -> Response:
    if any(value < 1 or value > 4294967295 for value in tid):
        raise HTTPException(status_code=422, detail='Invalid thread ID')
    return Response(content=json.dumps(rating_response(session, tid)), media_type='application/json',
                    headers={'Cache-Control': 'no-store'})


@router.get('/mods/{tid}/rating', response_model=RatingSummary)
def get_mod_rating(tid: int, session: Session = Depends(get_session)) -> Response:
    if tid < 1 or tid > 4294967295:
        raise HTTPException(status_code=422, detail='Invalid thread ID')
    data = rating_response(session, [tid]).get(tid)
    if data is None:
        raise HTTPException(status_code=404, detail='Mod not found', headers={'Cache-Control': 'no-store'})
    return Response(content=json.dumps(data), media_type='application/json', headers={'Cache-Control': 'no-store'})
