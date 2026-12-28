# coding: utf-8
"""delta_trace_db の既存テストを、ディスク版の上でそのまま動かすための薄い覆い。"""
import tempfile

from delta_trace_db import Collection, DeltaTraceDatabase, RawQueryBuilder

from delta_trace_db_disk import DeltaTraceDiskDatabase


class DiskAsMemory(DeltaTraceDiskDatabase):
    class_name = DeltaTraceDatabase.class_name
    version = DeltaTraceDatabase.version

    def __init__(self):
        self._tmp = tempfile.TemporaryDirectory()
        super().__init__(self._tmp.name + "/db", sync=False)

    @classmethod
    def from_dict(cls, src):
        db = cls()
        db.import_dict(src)
        return db

    def clone(self):
        return type(self).from_dict(self.to_dict())

    def find_collection(self, name):
        d = self.collection_to_dict(name)
        return None if d is None else Collection.from_dict(d)

    def collection(self, name):
        if name not in self.collection_names:
            self.collection_from_dict(name, {"data": [], "serialNum": 0})
        return self.find_collection(name)

    def remove_collection(self, name):
        self.execute_query(RawQueryBuilder.remove_collection(target=name).build())

    @property
    def raw(self):
        return {n: self.find_collection(n) for n in self.collection_names}

    def collection_from_dict(self, name, src):
        super().collection_from_dict(name, src)
        return self.find_collection(name)

    collection_from_dict_keep_listener = collection_from_dict

    def __del__(self):
        self.close()
        self._tmp.cleanup()
