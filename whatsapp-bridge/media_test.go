package main

import (
	"crypto/sha256"
	"os"
	"path/filepath"
	"testing"
	"time"
)

const testChat = "123@g.us"

func writeFile(t *testing.T, path string, data []byte) {
	t.Helper()
	if err := os.MkdirAll(filepath.Dir(path), 0755); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(path, data, 0644); err != nil {
		t.Fatal(err)
	}
}

// Kommen zwei Bilder in derselben Sekunde an, haben sie denselben Dateinamen.
// Die Bridge darf dann nicht für beide die zuerst geladene Datei liefern.
func TestDownloadMediaGleicherDateiname(t *testing.T) {
	t.Chdir(t.TempDir())
	store, err := NewMessageStore()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	const name = "image_20261223_071403.jpg"
	inhalt := map[string][]byte{"ID_A": []byte("bild a"), "ID_B": []byte("bild b")}
	if err := store.StoreChat(testChat, "Test", time.Now()); err != nil {
		t.Fatal(err)
	}
	for id, data := range inhalt {
		sum := sha256.Sum256(data)
		// Ohne media_key: Was nicht lokal liegt, kann nicht geladen werden.
		if err := store.StoreMessage(id, testChat, "x", "", time.Now(), false,
			"image", name, "", "", nil, sum[:], nil, 0); err != nil {
			t.Fatal(err)
		}
	}
	pruefe := func(id string) {
		t.Helper()
		ok, _, filename, path, err := downloadMedia(nil, store, id, testChat)
		if !ok || err != nil {
			t.Fatalf("%s: ok=%v err=%v", id, ok, err)
		}
		if got, _ := os.ReadFile(path); string(got) != string(inhalt[id]) {
			t.Errorf("%s: falscher Inhalt %q", id, got)
		}
		if filename != name || filepath.Base(path) != name {
			t.Errorf("%s: Dateiname %q, Pfad %q", id, filename, path)
		}
	}

	// Altbestand: Datei direkt im Chat-Ordner, sie gehört zu A.
	chatDir := filepath.Join("store", testChat)
	writeFile(t, filepath.Join(chatDir, name), inhalt["ID_A"])
	pruefe("ID_A")
	if ok, _, _, path, _ := downloadMedia(nil, store, "ID_B", testChat); ok {
		t.Fatalf("ID_B bekommt fremde Datei %s", path)
	}

	// Neue Ablage: beide Dateien liegen nebeneinander.
	for id, data := range inhalt {
		writeFile(t, mediaPath(chatDir, id, name), data)
	}
	pruefe("ID_A")
	pruefe("ID_B")
}

func TestFindCachedMediaOhnePruefsumme(t *testing.T) {
	dir := t.TempDir()
	writeFile(t, mediaPath(dir, "ID", "a.jpg"), []byte("x"))
	if got := findCachedMedia(dir, "ID", "a.jpg", nil); got != "" {
		t.Errorf("ungeprüfte Datei geliefert: %s", got)
	}
}

// Dateinamen von Dokumenten bestimmt der Absender.
func TestMediaPathBleibtImChatOrdner(t *testing.T) {
	for _, c := range []struct{ id, name, want string }{
		{"ID", "Angebot Müller.pdf", "chat/ID/Angebot Müller.pdf"},
		{"ID", "../../whatsapp.db", "chat/ID/whatsapp.db"},
		{"ID", `..\..\whatsapp.db`, "chat/ID/whatsapp.db"},
		{"ID", "/etc/passwd", "chat/ID/passwd"},
		{"ID", "..", "chat/ID/media"},
		{"ID", "", "chat/ID/media"},
		{"../../x", "a.jpg", "chat/x/a.jpg"},
		{"..", "a.jpg", "chat/media/a.jpg"},
	} {
		if got := mediaPath("chat", c.id, c.name); got != c.want {
			t.Errorf("mediaPath(%q, %q) = %q, want %q", c.id, c.name, got, c.want)
		}
	}
}
