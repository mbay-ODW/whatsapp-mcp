package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/mdp/qrterminal"
	"go.mau.fi/whatsmeow"
	waLog "go.mau.fi/whatsmeow/util/log"
)

// PairingState is what GET /api/pairing returns.
type PairingState struct {
	// Status: starting, waiting (code or QR shown), paired, timeout, error, logged_out
	Status string `json:"status"`
	// Method: "phone" (WHATSAPP_PAIR_PHONE set) or "qr"
	Method string `json:"method,omitempty"`
	// PairCode: 8-character code for "Link with phone number", formatted XXXX-XXXX
	PairCode string `json:"pair_code,omitempty"`
	// Phone: the number the code was requested for (digits only)
	Phone string `json:"phone,omitempty"`
	// QR: raw QR string (render it with any QR tool, e.g. qrencode -t ansiutf8)
	QR string `json:"qr,omitempty"`
	// QRExpiresAt: when the current QR string is replaced
	QRExpiresAt *time.Time `json:"qr_expires_at,omitempty"`
	Error       string     `json:"error,omitempty"`
	UpdatedAt   time.Time  `json:"updated_at"`
}

type pairingStore struct {
	mu    sync.RWMutex
	state PairingState
}

var pairing = &pairingStore{state: PairingState{Status: "starting", UpdatedAt: time.Now()}}

func (p *pairingStore) set(f func(*PairingState)) {
	p.mu.Lock()
	defer p.mu.Unlock()
	f(&p.state)
	p.state.UpdatedAt = time.Now()
}

func (p *pairingStore) get() PairingState {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.state
}

// handlePairing serves GET /api/pairing. ?format=text returns only the
// pairing code (or the raw QR string) as plain text.
func handlePairing(w http.ResponseWriter, r *http.Request) {
	if r.Method != http.MethodGet {
		http.Error(w, "Method not allowed", http.StatusMethodNotAllowed)
		return
	}
	st := pairing.get()
	if r.URL.Query().Get("format") == "text" {
		w.Header().Set("Content-Type", "text/plain; charset=utf-8")
		switch {
		case st.PairCode != "":
			fmt.Fprintln(w, st.PairCode)
		case st.QR != "":
			fmt.Fprintln(w, st.QR)
		default:
			fmt.Fprintln(w, st.Status)
		}
		return
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(st)
}

// normalizePairPhone turns "+49 151 2345-678" or "0049..." into "491512345678".
func normalizePairPhone(raw string) string {
	var b strings.Builder
	for _, r := range raw {
		if r >= '0' && r <= '9' {
			b.WriteRune(r)
		}
	}
	return strings.TrimPrefix(b.String(), "00")
}

// formatPairCode inserts a dash in the middle of an 8-character code.
func formatPairCode(code string) string {
	if len(code) == 8 && !strings.Contains(code, "-") {
		return code[:4] + "-" + code[4:]
	}
	return code
}

// pairNewDevice links a new device. With WHATSAPP_PAIR_PHONE set it requests
// a pairing code (Linked devices → Link with phone number), otherwise it shows
// the QR code. Returns true once paired.
func pairNewDevice(client *whatsmeow.Client, logger waLog.Logger) bool {
	phone := normalizePairPhone(os.Getenv("WHATSAPP_PAIR_PHONE"))
	method := "qr"
	if phone != "" {
		method = "phone"
	}
	pairing.set(func(s *PairingState) { s.Method = method; s.Phone = phone })

	qrChan, err := client.GetQRChannel(context.Background())
	if err != nil {
		logger.Errorf("Failed to get QR channel: %v", err)
		pairing.set(func(s *PairingState) { s.Status = "error"; s.Error = err.Error() })
		return false
	}
	if err := client.Connect(); err != nil {
		logger.Errorf("Failed to connect: %v", err)
		pairing.set(func(s *PairingState) { s.Status = "error"; s.Error = err.Error() })
		return false
	}

	codeRequested := false
	for evt := range qrChan {
		switch evt.Event {
		case whatsmeow.QRChannelEventCode:
			expires := time.Now().Add(evt.Timeout)
			pairing.set(func(s *PairingState) {
				s.Status = "waiting"
				s.QR = evt.Code
				s.QRExpiresAt = &expires
			})
			if method == "phone" {
				// whatsmeow requires the first QR event before PairPhone.
				if !codeRequested {
					codeRequested = true
					code, err := client.PairPhone(context.Background(), phone, true, whatsmeow.PairClientChrome, "Chrome (Linux)")
					if err != nil {
						logger.Errorf("Pairing code request for %s failed: %v (falling back to QR code)", phone, err)
						pairing.set(func(s *PairingState) { s.Method = "qr"; s.Error = err.Error() })
						method = "qr"
					} else {
						code = formatPairCode(code)
						pairing.set(func(s *PairingState) { s.PairCode = code })
						printPairCode(code, phone)
						continue
					}
				} else {
					continue // pairing code stays valid, no new QR needed
				}
			}
			fmt.Println("\nScan this QR code with your WhatsApp app:")
			qrterminal.GenerateHalfBlock(evt.Code, qrterminal.L, os.Stdout)
			fmt.Println("Raw QR string (also at GET /api/pairing):", evt.Code)
		case "success":
			pairing.set(func(s *PairingState) {
				s.Status = "paired"
				s.PairCode = ""
				s.QR = ""
				s.QRExpiresAt = nil
				s.Error = ""
			})
			fmt.Println("\nSuccessfully connected and authenticated!")
			return true
		case "timeout":
			pairing.set(func(s *PairingState) { s.Status = "timeout"; s.PairCode = ""; s.QR = ""; s.QRExpiresAt = nil })
			logger.Errorf("Timeout waiting for pairing; restart the bridge for a new code")
			return false
		default:
			msg := evt.Event
			if evt.Error != nil {
				msg = fmt.Sprintf("%s: %v", evt.Event, evt.Error)
			}
			logger.Warnf("Pairing event: %s", msg)
			if strings.HasPrefix(evt.Event, "err") {
				pairing.set(func(s *PairingState) { s.Status = "error"; s.Error = msg })
				return false
			}
		}
	}
	logger.Errorf("Pairing channel closed without success")
	pairing.set(func(s *PairingState) { s.Status = "error"; s.Error = "pairing channel closed" })
	return false
}

func printPairCode(code, phone string) {
	line := strings.Repeat("=", 52)
	fmt.Println()
	fmt.Println(line)
	fmt.Printf("  WHATSAPP PAIRING CODE:   %s\n", code)
	fmt.Printf("  Phone: +%s\n", phone)
	fmt.Println("  WhatsApp → Linked devices → Link a device →")
	fmt.Println("  Link with phone number instead → enter the code")
	fmt.Println("  Also available at GET /api/pairing (Docker network)")
	fmt.Println(line)
	fmt.Println()
}
