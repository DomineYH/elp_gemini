"""#374: 문서 목록은 file_search_stores.documents.list(parent=...)로 가져온다.

가짜 client는 google-genai 1.60.0의 실제 인터페이스(spec)만 가진다.
없는 list_documents를 부르면 AttributeError가 난다.
"""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.genai.documents import Documents
from google.genai.file_search_stores import FileSearchStores


def _fake_service(store_display_name, docs):
    store = SimpleNamespace(
        display_name=store_display_name, name="fileSearchStores/s1"
    )
    stores = Mock(spec=FileSearchStores)
    stores.list.return_value = [store]
    stores.documents = Mock(spec=Documents)
    stores.documents.list.return_value = docs
    return SimpleNamespace(client=SimpleNamespace(file_search_stores=stores))


def test_fake_client_has_no_list_documents():
    stores = _fake_service("user-1-store", []).client.file_search_stores
    with pytest.raises(AttributeError):
        stores.list_documents
