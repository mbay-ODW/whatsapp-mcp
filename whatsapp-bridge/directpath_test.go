package main

import "testing"

func TestExtractDirectPathFromURLBehaeltQuery(t *testing.T) {
	url := "https://mmg.whatsapp.net/v/t62.7118-24/123_456_n.enc?ccb=11-4&oh=01_Q5Aa&oe=6789ABCD&_nc_sid=5e03e0&mms3=true"
	want := "/v/t62.7118-24/123_456_n.enc?ccb=11-4&oh=01_Q5Aa&oe=6789ABCD&_nc_sid=5e03e0&mms3=true"
	if got := extractDirectPathFromURL(url); got != want {
		t.Fatalf("got %q, want %q", got, want)
	}
}

func TestExtractDirectPathFromURLOhneDomain(t *testing.T) {
	if got := extractDirectPathFromURL("kaputt"); got != "kaputt" {
		t.Fatalf("got %q", got)
	}
}
