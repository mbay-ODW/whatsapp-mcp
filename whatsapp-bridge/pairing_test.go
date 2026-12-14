package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestNormalizePairPhone(t *testing.T) {
	cases := map[string]string{
		"491512345678":       "491512345678",
		"+49 151 2345-678":   "491512345678",
		"0049 (151) 2345678": "491512345678",
		"":                   "",
	}
	for in, want := range cases {
		if got := normalizePairPhone(in); got != want {
			t.Errorf("normalizePairPhone(%q) = %q, want %q", in, got, want)
		}
	}
}

func TestFormatPairCode(t *testing.T) {
	if got := formatPairCode("ABCD1234"); got != "ABCD-1234" {
		t.Errorf("got %q", got)
	}
	if got := formatPairCode("ABCD-1234"); got != "ABCD-1234" {
		t.Errorf("got %q", got)
	}
}

func TestHandlePairing(t *testing.T) {
	pairing.set(func(s *PairingState) {
		s.Status = "waiting"
		s.Method = "phone"
		s.PairCode = "ABCD-1234"
		s.QR = "2@raw"
	})
	rec := httptest.NewRecorder()
	handlePairing(rec, httptest.NewRequest(http.MethodGet, "/api/pairing", nil))
	var st PairingState
	if err := json.NewDecoder(rec.Body).Decode(&st); err != nil {
		t.Fatal(err)
	}
	if st.PairCode != "ABCD-1234" || st.QR != "2@raw" || st.Status != "waiting" {
		t.Errorf("unexpected state %+v", st)
	}

	rec = httptest.NewRecorder()
	handlePairing(rec, httptest.NewRequest(http.MethodGet, "/api/pairing?format=text", nil))
	if strings.TrimSpace(rec.Body.String()) != "ABCD-1234" {
		t.Errorf("text format: %q", rec.Body.String())
	}

	rec = httptest.NewRecorder()
	handlePairing(rec, httptest.NewRequest(http.MethodPost, "/api/pairing", nil))
	if rec.Code != http.StatusMethodNotAllowed {
		t.Errorf("POST: status %d", rec.Code)
	}
}
