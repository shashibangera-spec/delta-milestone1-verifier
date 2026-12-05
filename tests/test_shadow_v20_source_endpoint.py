import unittest

from amt_engine.playbook_v20_shadow_logger import (
    DATABASE,
    SOURCE_HOSTS,
    ShadowLoggerError,
    _validate_readonly_url,
)


class ShadowV20SourceEndpointTests(unittest.TestCase):
    def test_direct_source_endpoint_is_accepted(self):
        host = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
        parsed = _validate_readonly_url(
            f"postgresql://readonly:secret@{host}/{DATABASE}", SOURCE_HOSTS, "source branch"
        )
        self.assertEqual(parsed.hostname, host)

    def test_pooler_source_endpoint_is_accepted(self):
        host = "ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech"
        parsed = _validate_readonly_url(
            f"postgresql://readonly:secret@{host}/{DATABASE}", SOURCE_HOSTS, "source branch"
        )
        self.assertEqual(parsed.hostname, host)

    def test_unapproved_branch_endpoint_is_rejected(self):
        url = f"postgresql://readonly:secret@ep-unapproved.c-2.ap-southeast-1.aws.neon.tech/{DATABASE}"
        with self.assertRaisesRegex(ShadowLoggerError, "not pinned"):
            _validate_readonly_url(url, SOURCE_HOSTS, "source branch")

    def test_wrong_database_is_rejected_even_on_approved_host(self):
        host = "ep-sparkling-queen-aoqgp0mw-pooler.c-2.ap-southeast-1.aws.neon.tech"
        with self.assertRaisesRegex(ShadowLoggerError, "database must"):
            _validate_readonly_url(f"postgresql://readonly:secret@{host}/other_db", SOURCE_HOSTS, "source branch")

    def test_non_postgres_scheme_is_rejected(self):
        host = "ep-sparkling-queen-aoqgp0mw.c-2.ap-southeast-1.aws.neon.tech"
        with self.assertRaisesRegex(ShadowLoggerError, "not pinned"):
            _validate_readonly_url(f"https://readonly:secret@{host}/{DATABASE}", SOURCE_HOSTS, "source branch")


if __name__ == "__main__":
    unittest.main()
