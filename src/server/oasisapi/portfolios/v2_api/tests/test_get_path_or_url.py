from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from src.server.oasisapi.portfolios.models import get_path_or_url


class FakeRemoteFile:
    """ Mimics a FieldFile on a remote storage backend: no local path, only a URL """
    name = 'abc123.csv'
    url = 'https://bucket.s3.amazonaws.com/oasis/files/abc123.csv'
    storage = SimpleNamespace(location='oasis/files')

    @property
    def path(self):
        raise NotImplementedError("This backend doesn't support absolute paths.")


class FakeLocalFile:
    path = '/shared-fs/abc123.csv'


def related(file):
    return SimpleNamespace(file=file)


class GetPathOrUrl(SimpleTestCase):
    def test_no_file___none_returned(self):
        self.assertIsNone(get_path_or_url(None))
        self.assertIsNone(get_path_or_url(related(None)))

    def test_local_storage___path_returned(self):
        self.assertEqual(get_path_or_url(related(FakeLocalFile())), '/shared-fs/abc123.csv')

    @override_settings(STORAGE_TYPE='s3', AWS_SHARED_BUCKET=True)
    def test_s3_shared_bucket___object_key_returned(self):
        self.assertEqual(get_path_or_url(related(FakeRemoteFile())), 'oasis/files/abc123.csv')

    @override_settings(STORAGE_TYPE='s3', AWS_SHARED_BUCKET=False)
    def test_s3_not_shared___url_returned(self):
        self.assertEqual(get_path_or_url(related(FakeRemoteFile())), FakeRemoteFile.url)

    @override_settings(STORAGE_TYPE='azure', AZURE_SHARED_CONTAINER=True)
    def test_azure_shared_container___object_key_returned(self):
        self.assertEqual(get_path_or_url(related(FakeRemoteFile())), 'oasis/files/abc123.csv')

    @override_settings(STORAGE_TYPE='azure', AZURE_SHARED_CONTAINER=False)
    def test_azure_not_shared___url_returned(self):
        self.assertEqual(get_path_or_url(related(FakeRemoteFile())), FakeRemoteFile.url)
