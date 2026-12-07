"""Account-owned search subscriptions and bookmarks for the shared notice library."""
import json
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, HTTPException, Path, Query, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator
from .storage.workbench import exclusion_terms


class PersonalInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class SearchFilters(PersonalInput):
    q: str = Field(default='', max_length=300)
    refine: str = Field(default='', max_length=300)
    exclude: str = Field(default='', max_length=300)
    region: str = Field(default='', max_length=100)
    industry: str = Field(default='', max_length=100)
    category: str = Field(default='', max_length=100)
    source: str = Field(default='', max_length=100)
    source_sector: str = Field(default='', max_length=100)
    notice_type: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(default_factory=list, max_length=100)
    date_from: date | None = None
    date_to: date | None = None
    recent_days: Literal[0, 1, 7, 30] = 0
    scope: Literal['all', 'title'] = 'all'
    availability: Literal['active', 'open', 'unknown', 'closed', 'all'] = 'all'
    tracked: bool = False

    @model_validator(mode='after')
    def validate_filters(self):
        exclusion_terms(self.exclude)
        if self.date_from and self.date_to and self.date_from > self.date_to:
            raise ValueError('开始日期不能晚于结束日期')
        if self.recent_days and (self.date_from or self.date_to):
            raise ValueError('快捷日期范围和自定义日期只能选择一种')
        return self


class SubscriptionInput(PersonalInput):
    name: str = Field(min_length=1, max_length=80)
    filters: SearchFilters


MAX_ROWID = 2**63 - 1
ProjectKey = Annotated[str, Path(min_length=1, max_length=128)]
SubscriptionKey = Annotated[int, Path(gt=0, le=MAX_ROWID)]


class ReadInput(PersonalInput):
    snapshot: int = Field(ge=0, le=MAX_ROWID)


def personal_router(accounts, store, notice_access, query_source_scope):
    router = APIRouter(prefix='/api/personal')

    def subscription(db, user_id, key):
        row = db.execute('SELECT id,name,filters,read_through FROM personal_subscriptions WHERE user_id=? AND id=?',
                         (user_id, key)).fetchone()
        if row is None:
            raise KeyError(key)
        return row

    def info(row, user):
        filters = json.loads(row['filters'])
        restricted = not user['source_access'] and bool(filters.get('source') or filters.get('source_sector'))
        if restricted:
            filters.pop('source', None)
            filters.pop('source_sector', None)
        return {'id': row['id'], 'name': row['name'], 'filters': filters, 'restricted': restricted}

    def require_filter_access(filters, user):
        if not user['source_access'] and (filters.source or filters.source_sector):
            raise HTTPException(403, '当前账号无法使用网站来源筛选')

    @router.get('/subscriptions')
    def subscriptions(request: Request):
        user = request.state.user
        with accounts.connection() as db:
            rows = db.execute('SELECT id,name,filters FROM personal_subscriptions WHERE user_id=? ORDER BY id DESC',
                              (user['id'],))
            return {'items': [info(r, user) for r in rows]}

    @router.post('/subscriptions', status_code=201)
    def save_subscription(request: Request, body: SubscriptionInput):
        user = request.state.user
        require_filter_access(body.filters, user)
        filters = body.filters.model_dump(mode='json', exclude_defaults=True)
        encoded = json.dumps(filters, sort_keys=True, ensure_ascii=False)
        with accounts.connection() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT id,name,filters FROM personal_subscriptions WHERE user_id=? AND name=?',
                             (user['id'], body.name)).fetchone()
            if row:
                if row['filters'] != encoded:
                    raise HTTPException(409, '已有同名订阅，请换一个名称')
                return info(row, user)
            key = db.execute('INSERT INTO personal_subscriptions(user_id,name,filters,read_through) VALUES (?,?,?,?)',
                             (user['id'], body.name, encoded, store.latest_project_rowid())).lastrowid
            return info(subscription(db, user['id'], key), user)

    @router.delete('/subscriptions/{key}')
    def delete_subscription(request: Request, key: SubscriptionKey):
        with accounts.connection() as db:
            count = db.execute('DELETE FROM personal_subscriptions WHERE user_id=? AND id=?',
                               (request.state.user['id'], key)).rowcount
            if not count:
                raise KeyError(key)
        return {'deleted': True}

    @router.get('/subscriptions/{key}/projects')
    def subscription_results(request: Request, key: SubscriptionKey, new_only: bool = True,
                             snapshot: int | None = Query(None, ge=0, le=MAX_ROWID),
                             offset: int = Query(0, ge=0, le=MAX_ROWID), limit: int = Query(20, ge=1, le=100)):
        user = request.state.user
        with accounts.connection() as db:
            row = subscription(db, user['id'], key)
        filters = SearchFilters.model_validate_json(row['filters'])
        require_filter_access(filters, user)
        sources = query_source_scope(filters.industry, filters.source_sector)
        params = filters.model_dump(mode='json', exclude={'source_sector'}, exclude_none=True)
        latest = store.latest_project_rowid()
        upper = latest if snapshot is None else min(snapshot, latest)
        result = store.search(**params, offset=offset, limit=limit, source_access=notice_access(request),
                              source_ids=sources['ids'] if sources is not None else None,
                              source_names=sources['names'] if sources is not None else (),
                              after_rowid=row['read_through'] if new_only else None, through_rowid=upper)
        return {**result, 'snapshot': upper}

    @router.post('/subscriptions/{key}/read')
    def read_subscription(request: Request, key: SubscriptionKey, body: ReadInput):
        if body.snapshot > store.latest_project_rowid():
            raise ValueError('无效的公告快照')
        with accounts.connection() as db:
            changed = db.execute('''UPDATE personal_subscriptions SET read_through=max(read_through,?)
                                    WHERE user_id=? AND id=?''', (body.snapshot, request.state.user['id'], key)).rowcount
            if not changed:
                raise KeyError(key)
        return {'read': True}

    @router.get('/favorites')
    def favorites(request: Request, offset: int = Query(0, ge=0, le=MAX_ROWID), limit: int = Query(20, ge=1, le=100)):
        with accounts.connection() as db:
            ids = [r[0] for r in db.execute('SELECT project_id FROM personal_favorites WHERE user_id=?',
                                            (request.state.user['id'],))]
        return store.search(project_ids=ids, offset=offset, limit=limit, source_access=notice_access(request))

    @router.get('/favorites/status')
    def favorites_status(request: Request, ids: list[str] = Query(max_length=100)):
        keys = tuple(dict.fromkeys(ids))
        if any(not key or len(key) > 128 for key in keys):
            raise ValueError('无效的公告编号')
        with accounts.connection() as db:
            rows = db.execute('SELECT project_id FROM personal_favorites WHERE user_id=? AND project_id IN ('
                              + ','.join('?' for _ in keys) + ')', (request.state.user['id'], *keys))
            return {'ids': [r[0] for r in rows]}

    @router.put('/favorites/{project_id}')
    def add_favorite(request: Request, project_id: ProjectKey):
        with store.connection() as db:
            if not db.execute('SELECT 1 FROM projects WHERE id=? AND search_visible=1', (project_id,)).fetchone():
                raise KeyError(project_id)
        with accounts.connection() as db:
            db.execute('INSERT OR IGNORE INTO personal_favorites(user_id,project_id) VALUES (?,?)',
                       (request.state.user['id'], project_id))
        return {'favorited': True}

    @router.delete('/favorites/{project_id}')
    def remove_favorite(request: Request, project_id: ProjectKey):
        with accounts.connection() as db:
            db.execute('DELETE FROM personal_favorites WHERE user_id=? AND project_id=?',
                       (request.state.user['id'], project_id))
        return {'favorited': False}

    return router
