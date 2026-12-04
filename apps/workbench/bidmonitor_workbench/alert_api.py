"""Admin controls for matching new announcements and notifying subscribed contacts."""
import sqlite3
from threading import BoundedSemaphore
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from .alerts_providers import AlertProviderError


class AlertRulesInput(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    include_words: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=40)
    exclude_words: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(default_factory=list, max_length=40)
    ai_prompt: str = Field(default='', max_length=1000)


class AlertSampleInput(AlertRulesInput):
    project_id: str = Field(min_length=1, max_length=128, pattern=r'^[A-Za-z0-9_-]+$')


class AlertContactInput(AlertRulesInput):
    name: str = Field(default='', max_length=80)
    enabled: bool = False
    channels: dict[Literal['email', 'wechat', 'sms', 'voice'], Annotated[str, Field(max_length=254)]] = Field(default_factory=dict)


class AlertContactCreate(AlertContactInput):
    create_key: UUID


class AlertContactUpdate(AlertContactInput):
    revision: int = Field(ge=1)


def alert_router(service, providers):
    router = APIRouter(prefix='/api/admin/alerts')
    sample_slots = BoundedSemaphore(2)

    @router.get('')
    def overview():
        channels = {name: providers.ready(name) for name in ('email', 'wechat', 'sms', 'voice', 'ai')}
        return {'contacts': service.list_contacts(), 'events': service.events(limit=50),
                'channels': channels, 'outbound_enabled': providers.outbound_enabled}

    @router.post('/contacts', status_code=201)
    def add(body: AlertContactCreate):
        return service.save_contact(None, body.model_dump(mode='json'))

    @router.put('/contacts/{contact_id}')
    def update(contact_id: int, body: AlertContactUpdate):
        return service.save_contact(contact_id, body.model_dump())

    @router.delete('/contacts/{contact_id}')
    def delete(contact_id: int, revision: Annotated[int, Query(ge=1)]):
        service.delete_contact(contact_id, revision)
        return {'deleted': True}

    @router.post('/preview')
    def preview(body: AlertContactInput):
        return service.preview(body.model_dump())

    @router.post('/review')
    def review(body: AlertSampleInput):
        if not providers.ready('ai'):
            raise HTTPException(503, '请先在服务端开启外发并配置 AI 复核')
        if not sample_slots.acquire(blocking=False):
            raise HTTPException(429, '其他公告正在试筛，请稍后重试', headers={'Retry-After': '5'})
        try:
            return service.review_sample(body.project_id, body.model_dump(exclude={'project_id'}))
        except AlertProviderError:
            raise HTTPException(502, 'AI 服务未返回有效判断，请稍后重试或检查服务端配置') from None
        except sqlite3.OperationalError:
            raise HTTPException(503, '公告库暂时无法读取，请稍后重试') from None
        finally:
            sample_slots.release()

    return router
