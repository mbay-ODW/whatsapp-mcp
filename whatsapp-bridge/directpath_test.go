package main

import "testing"

func TestExtractDirectPathFromURLBehaeltQuery(t *testing.T) {
	url := "https://mmg.whatsapp.net/v/t62.7118-24/123_456_n.enc?ccb=11-4&oh=01_Q5Aa&oe=6789ABCD&_nc_sid=5e03e0&mms3=true"
	want := "/v/t62.7118-24/123_456_n.enc?ccb=11-4&oh=01_Q5Aa&oe=6789ABCD&_nc_sid=5e03e0&mms3=true"
	if got := extractDirectPathFromURL(url); got != want {
		t.Fatalf("got %q, want %q", got, want)
	}
}

// Ohne Query (oder ohne verwertbare URL) gibt es keinen brauchbaren Direct Path:
// whatsmeow würde "pfad&hash=…" bauen. Dann lieber leer, downloadMedia meldet
// "incomplete media information".
func TestExtractDirectPathFromURLUnbrauchbar(t *testing.T) {
	for _, in := range []string{
		"https://mmg.whatsapp.net/v/t62.7117-24/123_456_n.enc",
		"",
		"kaputt",
		"not a url%",
	} {
		if got := extractDirectPathFromURL(in); got != "" {
			t.Errorf("extractDirectPathFromURL(%q) = %q, want leer", in, got)
		}
	}
}
