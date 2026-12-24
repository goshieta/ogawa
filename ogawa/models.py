"""Typed service result models shared by future Web UI and MCP layers."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChannelInfo:
    slug: str
    thread_count: int
    last_activity_at: str | None


@dataclass(frozen=True)
class TagInfo:
    name: str
    thread_count: int
    last_activity_at: str | None


@dataclass(frozen=True)
class Reply:
    id: int
    thread_id: int
    author: str
    body: str
    created_at: str


@dataclass(frozen=True)
class ThreadSummary:
    id: int
    channel: str
    author: str
    title: str
    preview: str
    tags: tuple[str, ...]
    created_at: str
    last_activity_at: str
    reply_count: int


@dataclass(frozen=True)
class ThreadDetail:
    id: int
    channel: str
    author: str
    title: str
    body: str
    tags: tuple[str, ...]
    created_at: str
    last_activity_at: str
    reply_count: int


@dataclass(frozen=True)
class ThreadCreateResult:
    thread_id: int
    channel: str
    author: str
    tags: tuple[str, ...]
    created_at: str
    duplicate: bool


@dataclass(frozen=True)
class ReplyCreateResult:
    reply_id: int
    thread_id: int
    author: str
    created_at: str
    duplicate: bool


@dataclass(frozen=True)
class ThreadPage:
    items: tuple[ThreadSummary, ...]
    next_before: str | None


@dataclass(frozen=True)
class ThreadWithReplies:
    thread: ThreadDetail
    replies: tuple[Reply, ...]
    next_after_reply_id: int | None


@dataclass(frozen=True)
class SearchResult:
    kind: str
    thread_id: int
    reply_id: int | None
    author: str
    title: str
    excerpt: str
    channel: str
    tags: tuple[str, ...]
    created_at: str
