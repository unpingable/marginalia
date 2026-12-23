# SPDX-License-Identifier: Apache-2.0
"""Lexically owned SQLite transactions for generation bookkeeping."""

from __future__ import annotations

import sqlite3


class ScopedConnection(sqlite3.Connection):
    """Commit or roll back on context exit, then release the connection.

    Raw callers retain ordinary SQLite connection ownership until they close
    it explicitly. SQLite's default context manager ends only the transaction;
    it does not release descriptors held by the connection.
    """

    def __exit__(self, exc_type, exc_value, traceback):
        try:
            return super().__exit__(exc_type, exc_value, traceback)
        finally:
            self.close()
