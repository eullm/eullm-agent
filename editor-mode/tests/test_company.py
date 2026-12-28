"""The company's ISO certifications show on its own installation only."""

import pytest
from fastapi.testclient import TestClient

from editor import company
from editor.api import create_app

REGISTER = "https://www.iafcertsearch.org/certification/"


@pytest.mark.parametrize("url", ["https://app.redazia.com", "https://redazia.com/", "https://APP.redazia.com:443/x"])
def test_shown_on_the_company_s_own_installation(url):
    assert company.certifications(url) == company.CERTIFICATIONS


@pytest.mark.parametrize("url", ["", "http://127.0.0.1:8090", "https://news.example.com", "https://notredazia.com",
                                 "https://app.redazia.com.example.org", "https://example.org/app.redazia.com",
                                 "http://[bad"])
def test_hidden_on_everyone_else_s(url):
    assert company.certifications(url) == ()


def test_login_page_links_the_register(db):
    page = TestClient(create_app(db, public_url="https://app.redazia.com")).get("/login", headers={"accept-language": "it"})
    assert "I3K Technologies Srl è azienda certificata" in page.text
    for name, url in company.CERTIFICATIONS:
        assert (f'<a href="{url}" target="_blank" rel="noopener noreferrer" '
                f'title="Verifica su IAF CertSearch">{name}</a>') in page.text
    # The address people open decides, whatever the name of the request.
    other = TestClient(create_app(db, public_url="https://news.example.com"), base_url="https://app.redazia.com")
    assert REGISTER not in other.get("/login").text


def test_without_a_public_url_the_address_of_the_request_decides(db):
    app = create_app(db)
    assert REGISTER in TestClient(app, base_url="https://app.redazia.com").get("/login").text
    assert REGISTER not in TestClient(app).get("/login").text
