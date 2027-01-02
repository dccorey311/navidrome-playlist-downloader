"""A list of downloads that is on disk before anybody is told of a change."""

import os
from collections import OrderedDict
import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
from typing import Any

from state_store import AtomicJsonStore, read_legacy_shelf
from download_info import DownloadInfo, _download_info_from_record, _download_info_to_record
from download_process import Download

log = logging.getLogger('ytdl')


class PersistentQueue:
    def __init__(self, name, path):
        self.identifier = name
        pdir = os.path.dirname(path)
        if pdir and not os.path.isdir(pdir):
            os.makedirs(pdir, exist_ok=True)
        self.legacy_path = path
        self.path = f"{path}.json"
        self.store = AtomicJsonStore(self.path, kind=f"persistent_queue:{name}")
        self.dict = OrderedDict()
        # A state write fsyncs twice (the file and its directory). On a slow or
        # contended filesystem that is seconds, and running it inline in an
        # async caller blocked the event loop -- every other request stalled
        # behind a single queue mutation. One dedicated thread keeps the writes
        # off the loop and, being single, keeps them ordered. The default
        # executor is not usable for this: extract_info shares it and can hold
        # its threads for minutes, which is exactly when state writes happen.
        self._store_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"state-{name}")
        # Guards the mutate-write-rollback section. The write is awaited now, so
        # without this two callers could interleave between changing self.dict
        # and persisting it, and a rollback could revert the wrong entry.
        self._lock = asyncio.Lock()

    def load(self):
        for k, v in self.saved_items():
            self.dict[k] = Download.record(v)

    def exists(self, key):
        return key in self.dict

    def get(self, key):
        return self.dict[key]

    def items(self):
        return self.dict.items()

    def saved_items(self):
        items = [
            (item["key"], _download_info_from_record(item["info"]))
            for item in self._load_state_items()
        ]
        return sorted(items, key=lambda item: item[1].timestamp)

    def _should_persist_entry(self, info: DownloadInfo | dict[str, Any]) -> bool:
        # Failed downloads need their compact playlist/channel context so a
        # retry after a server restart still resolves the original outtmpl.
        # Successful completed entries continue to omit extractor metadata.
        status = info.get("status") if isinstance(info, dict) else info.status
        return self.identifier != "completed" or status == "error"

    def _serialize_items(self):
        return [
            {
                "key": key,
                "info": _download_info_to_record(
                    download.info,
                    include_entry=self._should_persist_entry(download.info),
                ),
            }
            for key, download in self.dict.items()
        ]

    async def _save_dict_async(self):
        # Serialize on the event loop -- it is pure CPU and sub-millisecond --
        # and hand the finished payload to the writer thread. Serializing in the
        # thread instead would have it walk live DownloadInfo objects while the
        # loop mutates them.
        payload = {"items": self._serialize_items()}
        await asyncio.get_running_loop().run_in_executor(
            self._store_executor, self.store.save, payload)

    def _load_state_items(self):
        payload = self.store.load()
        if payload is not None:
            items = payload.get("items")
            if isinstance(items, list):
                compact_items = [
                    {
                        "key": item["key"],
                        "info": _download_info_to_record(
                            _download_info_from_record(item["info"]),
                            include_entry=self._should_persist_entry(item["info"]),
                        ),
                    }
                    for item in items
                    if isinstance(item, dict) and "key" in item and "info" in item
                ]
                if payload.get("schema_version") != self.store.schema_version or compact_items != items:
                    self._rewrite(compact_items)
                return compact_items
            log.warning("PersistentQueue:%s state file did not contain an items list", self.identifier)
            return []

        legacy_items = read_legacy_shelf(self.legacy_path)
        if legacy_items is None:
            return []

        items = [
            {
                "key": key,
                "info": _download_info_to_record(
                    value,
                    include_entry=self._should_persist_entry(value),
                ),
            }
            for key, value in sorted(legacy_items, key=lambda item: item[1].timestamp)
        ]
        self._rewrite(items)
        return items

    def _rewrite(self, items):
        """Save what was just read in today's format. The next change does it too,
        so a full disk must not keep the server from starting."""
        try:
            self.store.save({"items": items})
        except OSError:
            log.exception("Could not rewrite the %s list", self.identifier)

    async def put(self, value, *, must_save=True):
        await self.put_all([value], must_save=must_save)

    async def put_all(self, values, *, must_save=True):
        """Add downloads with one write: after an error, none of them is in the queue.

        Without *must_save* an error is only logged, and the next write catches up.
        """
        async with self._lock:
            before = OrderedDict(self.dict)
            self.dict.update((value.info.url, value) for value in values)
            try:
                await self._save_dict_async()
            except Exception:
                if must_save:
                    self.dict = before
                    raise
                log.exception("Could not save the %s list", self.identifier)

    async def delete(self, key, *, must_save=True):
        await self.delete_all([key], must_save=must_save)

    async def delete_all(self, keys, *, must_save=True):
        """Remove downloads with one write: after an error, all of them are still there."""
        async with self._lock:
            before = OrderedDict(self.dict)
            for key in keys:
                self.dict.pop(key, None)
            if len(self.dict) == len(before):
                return
            try:
                await self._save_dict_async()
            except Exception:
                if must_save:
                    self.dict = before
                    raise
                log.exception("Could not save the %s list", self.identifier)

    def empty(self):
        return not bool(self.dict)

    def close(self):
        # wait=True so a write already in flight reaches disk before the
        # process exits; there is at most one, and it is the newest state.
        self._store_executor.shutdown(wait=True)
