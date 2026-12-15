import sqlite3
import unittest
from unittest import mock

from src import db


class ConnectClosesOnPragmaErrorTest(unittest.TestCase):
    def test_pragma_failure_still_closes_connection(self):
        # 디스크 풀/IO 에러로 PRAGMA 가 터져도 연결이 닫혀야 fd 가 쌓이지 않는다
        conn = mock.MagicMock()
        conn.execute.side_effect = sqlite3.OperationalError("disk I/O error")
        with mock.patch.object(db.sqlite3, "connect", return_value=conn):
            with self.assertRaises(sqlite3.OperationalError):
                with db.connect():
                    pass
        conn.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
