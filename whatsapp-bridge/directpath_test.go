package main

import "testing"

func TestExtractDirectPathFromURL(t *testing.T) {
	cases := map[string]string{
		"https://mmg.whatsapp.net/v/t62.7117-24/123_456_n.enc?ccb=11-4&oh=01_A&oe=6790&_nc_sid=5e03e0&mms3=true": "/v/t62.7117-24/123_456_n.enc?ccb=11-4&oh=01_A&oe=6790&_nc_sid=5e03e0&mms3=true",
		"https://mmg.whatsapp.net/v/t62.7117-24/123_456_n.enc":                                                   "",
		"":           "",
		"not a url%": "",
	}
	for in, want := range cases {
		if got := extractDirectPathFromURL(in); got != want {
			t.Errorf("extractDirectPathFromURL(%q) = %q, want %q", in, got, want)
		}
	}
}
