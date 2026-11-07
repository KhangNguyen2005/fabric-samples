// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"errors"
	"math/big"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

func TestIndependentAssetsAndRotation(t *testing.T) {
	keys := map[string]bool{}
	users := map[string]int{}
	for slot := 0; slot < pilotSlots; slot++ {
		initial, final := pilotAsset("test", slot, false), pilotAsset("test", slot, true)
		if keys[initial.ID] || initial.ID != final.ID {
			t.Fatal("asset namespace collision")
		}
		keys[initial.ID] = true
		users[initial.Owner]++
		if initial.Owner == final.Owner {
			t.Fatal("owner did not rotate")
		}
		final.Owner = initial.Owner
		if final != initial {
			t.Fatal("transfer changed immutable fields")
		}
	}
	if len(keys) != 25 || len(users) != 5 {
		t.Fatal(keys, users)
	}
	for _, count := range users {
		if count != 5 {
			t.Fatal("unbalanced user workload")
		}
	}
	if pilotAsset("test", 4, true).Owner != "User1" {
		t.Fatal("User5 must wrap to User1")
	}
}

func TestDuplicateSigningIdentitiesRejectedBeforeNetworkUse(t *testing.T) {
	root := t.TempDir()
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "test"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour), IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign | x509.KeyUsageDigitalSignature}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	keyDER, err := x509.MarshalPKCS8PrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: keyDER})
	write := func(path string, data []byte) {
		t.Helper()
		if err := os.MkdirAll(filepath.Dir(path), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(path, data, 0600); err != nil {
			t.Fatal(err)
		}
	}
	write(filepath.Join(root, "tls.crt"), certPEM)
	for _, user := range []string{"User1", "User2"} {
		msp := filepath.Join(root, user+"@org1.example.com", "msp")
		write(filepath.Join(msp, "signcerts", "cert.pem"), certPEM)
		write(filepath.Join(msp, "keystore", "key.pem"), keyPEM)
	}
	_, _, err = connectPilotUsers(pilotOptions{Endpoint: "127.0.0.1:1", TLS: filepath.Join(root, "tls.crt"), Users: root})
	if err == nil || !strings.Contains(err.Error(), "duplicate signing certificate") {
		t.Fatalf("got %v", err)
	}
}

func TestProposalFailureIsConfirmedNotSubmitted(t *testing.T) {
	now := time.Now()
	r := transferPilot(context.Background(), nil, pilotAttempt{AttemptID: "test"}, now, now, errors.New("bad proposal"))
	if r.Category != "not_submitted" || r.Stage != "proposal" || r.Error != "bad proposal" || r.TransactionID != "" {
		t.Fatalf("unexpected outcome: %+v", r)
	}
}

func TestEvidenceCannotBeOverwritten(t *testing.T) {
	dir := t.TempDir()
	files, err := openPilotFiles(dir)
	if err != nil {
		t.Fatal(err)
	}
	files.close()
	if _, err := openPilotFiles(dir); err == nil {
		t.Fatal("existing run was accepted")
	}
}
