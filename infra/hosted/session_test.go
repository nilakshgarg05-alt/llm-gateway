package main

import (
	"net/http"
	"net/http/httptest"
	"net/url"
	"strings"
	"testing"
)

func TestSignInFlow(t *testing.T) {
	keys = secrets{"viewer", "test-password", "ingest-only"}
	h := browserHandler(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		w.WriteHeader(204)
	}))
	call := func(path string, form url.Values, cookie *http.Cookie) *httptest.ResponseRecorder {
		method := "GET"
		if form != nil {
			method = "POST"
		}
		r := httptest.NewRequest(method, "https://example.test"+path, strings.NewReader(form.Encode()))
		r.Header.Set("Content-Type", "application/x-www-form-urlencoded")
		if cookie != nil {
			r.AddCookie(cookie)
		}
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		return w
	}
	w := call("/", nil, nil)
	if w.Header().Get("Location") != "/login" || w.Header().Get("WWW-Authenticate") != "" {
		t.Fatal("missing form redirect")
	}
	w = call("/login", nil, nil)
	if w.Code != 200 || !strings.Contains(w.Body.String(), "current-password") {
		t.Fatal("missing form")
	}
	form := url.Values{"username": {"viewer"}, "password": {"ingest-only"}, "next": {"//example.org"}}
	w = call("/login", form, nil)
	if w.Code != 401 || len(w.Result().Cookies()) != 0 || strings.Contains(w.Body.String(), "ingest-only") {
		t.Fatal("invalid credential handling")
	}
	form.Set("password", keys.Password)
	w = call("/login", form, nil)
	if w.Code != 303 || w.Header().Get("Location") != "/" {
		t.Fatal("unsafe redirect")
	}
	cookie := w.Result().Cookies()[0]
	if !cookie.Secure || !cookie.HttpOnly || cookie.SameSite != http.SameSiteLaxMode {
		t.Fatal("missing cookie protection")
	}
	if !strings.Contains(call("/", nil, cookie).Body.String(), "Overview") {
		t.Fatal("missing overview")
	}
	for _, path := range []string{"/api/search", "/jaeger/", "/alerts/", "/prometheus/", "/d/llm-gw-ops/operations"} {
		if call(path, nil, cookie).Code != 204 || call(path, nil, nil).Code == 204 {
			t.Fatal(path)
		}
	}
	call("/logout", url.Values{}, cookie)
	if call("/api/search", nil, cookie).Code != 401 {
		t.Fatal("session still valid after logout")
	}
	if destination("/d/llm-gw-ops/operations?from=now-1h") != "/d/llm-gw-ops/operations?from=now-1h" {
		t.Fatal("lost dashboard link")
	}
	r := httptest.NewRequest("POST", "https://example.test/login", nil)
	r.Header.Set("Origin", "https://other.test")
	w = httptest.NewRecorder()
	h.ServeHTTP(w, r)
	if w.Code != 403 {
		t.Fatal("cross-origin form accepted")
	}
}
