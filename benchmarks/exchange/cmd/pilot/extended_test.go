// SPDX-License-Identifier: Apache-2.0
package main

import (
	"bytes"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding"
	"encoding/asn1"
	"encoding/json"
	"encoding/pem"
	"math/big"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"

	"github.com/cloudflare/circl/sign"
	"github.com/hyperledger/fabric-lib-go/bccsp/pq"
)

type testAltPubKeyInfo struct {
	Algorithm pkix.AlgorithmIdentifier
	PublicKey asn1.BitString
}

func buildPQTestCertAndKey(t *testing.T, a pq.Algorithm, ca *ecdsa.PrivateKey, cn string) ([]byte, []byte, sign.PublicKey) {
	t.Helper()
	key, err := a.GenerateKey()
	if err != nil {
		t.Fatalf("%s GenerateKey: %v", a.Name, err)
	}
	_, pub, err := pq.MarshalPublicKey(key.Public())
	if err != nil {
		t.Fatalf("%s MarshalPublicKey: %v", a.Name, err)
	}
	extValue, err := asn1.Marshal(testAltPubKeyInfo{
		Algorithm: pkix.AlgorithmIdentifier{Algorithm: a.OID()},
		PublicKey: asn1.BitString{Bytes: pub, BitLength: len(pub) * 8},
	})
	if err != nil {
		t.Fatalf("asn1.Marshal: %v", err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(time.Now().UnixNano()),
		Subject:      pkix.Name{CommonName: cn},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
		ExtraExtensions: []pkix.Extension{{
			Id:    asn1.ObjectIdentifier{2, 5, 29, 72},
			Value: extValue,
		}},
	}
	der, err := x509.CreateCertificate(rand.Reader, template, template, &ca.PublicKey, ca)
	if err != nil {
		t.Fatalf("CreateCertificate: %v", err)
	}
	rawKey, err := key.(encoding.BinaryMarshaler).MarshalBinary()
	if err != nil {
		t.Fatalf("MarshalBinary: %v", err)
	}
	certPEM := pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: der})
	keyPEM := pem.EncodeToMemory(&pem.Block{Type: a.PEMType(), Bytes: rawKey})
	return certPEM, keyPEM, key.Public().(sign.PublicKey)
}

func TestPQCertificateDetectionAndFullMessageSigning(t *testing.T) {
	ca, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	msg := []byte("fabric-gateway-full-message-proposal-payload-for-pq-verification-over-32-bytes")

	for _, alg := range pq.Algorithms() {
		t.Run(alg.Name, func(t *testing.T) {
			certPEM, keyPEM, pub := buildPQTestCertAndKey(t, alg, ca, "User1")
			mat, err := loadSigningMaterial("Org1MSP", certPEM, keyPEM, "")
			if err != nil {
				t.Fatalf("loadSigningMaterial: %v", err)
			}
			if !mat.IsPQ || mat.HashName != "NONE" {
				t.Fatalf("expected PQ with hash NONE, got IsPQ=%v HashName=%s", mat.IsPQ, mat.HashName)
			}
			digestOrMsg := mat.Hash(msg)
			if !bytes.Equal(digestOrMsg, msg) {
				t.Fatalf("expected hash.NONE to pass full message unchanged")
			}
			sig, err := mat.Sign(digestOrMsg)
			if err != nil {
				t.Fatalf("Sign failed: %v", err)
			}
			if !alg.Scheme().Verify(pub, msg, sig, nil) {
				t.Fatalf("PQ signature failed verification for %s", alg.Name)
			}
			if alg.Scheme().Verify(pub, []byte("tampered"), sig, nil) {
				t.Fatalf("PQ signature verified tampered message")
			}

			// Mismatched classical key must fail closed.
			ecDER, err := x509.MarshalPKCS8PrivateKey(ca)
			if err != nil {
				t.Fatal(err)
			}
			ecPEM := pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: ecDER})
			if _, err := loadSigningMaterial("Org1MSP", certPEM, ecPEM, ""); err == nil {
				t.Fatalf("expected error when pairing PQ certificate with classical key")
			}
		})
	}

	// Explicit -signature-scheme mismatch must be rejected.
	mldsa44Alg, ok := pq.Lookup("mldsa44")
	if !ok {
		t.Fatal("mldsa44 missing from pq registry")
	}
	certPEM, keyPEM, _ := buildPQTestCertAndKey(t, mldsa44Alg, ca, "User1")
	if _, err := loadSigningMaterial("Org1MSP", certPEM, keyPEM, "mldsa65"); err == nil || !strings.Contains(err.Error(), "does not match") {
		t.Fatalf("expected scheme mismatch error, got %v", err)
	}

	// Verify classical ECDSA uses SHA256 and Ed25519 uses NONE.
	ecTemplate := &x509.Certificate{
		SerialNumber: big.NewInt(1),
		Subject:      pkix.Name{CommonName: "ec"},
		NotBefore:    time.Now().Add(-time.Hour),
		NotAfter:     time.Now().Add(time.Hour),
		KeyUsage:     x509.KeyUsageDigitalSignature,
	}
	ecDER, err := x509.CreateCertificate(rand.Reader, ecTemplate, ecTemplate, &ca.PublicKey, ca)
	if err != nil {
		t.Fatal(err)
	}
	caPKCS8, err := x509.MarshalPKCS8PrivateKey(ca)
	if err != nil {
		t.Fatal(err)
	}
	ecMat, err := loadSigningMaterial("Org1MSP", pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: ecDER}), pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: caPKCS8}), "ecdsa-p256")
	if err != nil {
		t.Fatalf("classical ECDSA load failed: %v", err)
	}
	expectedDigest := sha256.Sum256(msg)
	if ecMat.IsPQ || ecMat.HashName != "SHA256" || !bytes.Equal(ecMat.Hash(msg), expectedDigest[:]) {
		t.Fatalf("unexpected ECDSA material: %+v", ecMat)
	}

	edPub, edPriv, err := ed25519.GenerateKey(rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	edCertDER, err := x509.CreateCertificate(rand.Reader, ecTemplate, ecTemplate, edPub, edPriv)
	if err != nil {
		t.Fatal(err)
	}
	edKeyDER, err := x509.MarshalPKCS8PrivateKey(edPriv)
	if err != nil {
		t.Fatal(err)
	}
	edMat, err := loadSigningMaterial("Org1MSP", pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: edCertDER}), pem.EncodeToMemory(&pem.Block{Type: "PRIVATE KEY", Bytes: edKeyDER}), "ed25519")
	if err != nil {
		t.Fatalf("Ed25519 load failed: %v", err)
	}
	if edMat.IsPQ || edMat.HashName != "NONE" || !bytes.Equal(edMat.Hash(msg), msg) {
		t.Fatalf("unexpected Ed25519 material: %+v", edMat)
	}

	// End-to-end connectPilotUsers with two distinct ML-DSA-44 user directories.
	root := t.TempDir()
	tlsDER, err := x509.CreateCertificate(rand.Reader, &x509.Certificate{
		SerialNumber: big.NewInt(9), Subject: pkix.Name{CommonName: "tls"},
		NotBefore: time.Now().Add(-time.Hour), NotAfter: time.Now().Add(time.Hour),
		IsCA: true, BasicConstraintsValid: true, KeyUsage: x509.KeyUsageCertSign,
	}, &x509.Certificate{SerialNumber: big.NewInt(9)}, &ca.PublicKey, ca)
	if err != nil {
		t.Fatal(err)
	}
	tlsPath := filepath.Join(root, "tls.crt")
	if err := os.WriteFile(tlsPath, pem.EncodeToMemory(&pem.Block{Type: "CERTIFICATE", Bytes: tlsDER}), 0600); err != nil {
		t.Fatal(err)
	}
	for _, user := range []string{"User1", "User2"} {
		uCert, uKey, _ := buildPQTestCertAndKey(t, mldsa44Alg, ca, user)
		msp := filepath.Join(root, user+"@org1.example.com", "msp")
		if err := os.MkdirAll(filepath.Join(msp, "signcerts"), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.MkdirAll(filepath.Join(msp, "keystore"), 0700); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(msp, "signcerts", "cert.pem"), uCert, 0600); err != nil {
			t.Fatal(err)
		}
		if err := os.WriteFile(filepath.Join(msp, "keystore", "key.pem"), uKey, 0600); err != nil {
			t.Fatal(err)
		}
	}
	users, conn, err := connectPilotUsers(pilotOptions{
		Endpoint: "127.0.0.1:1", Peer: "peer0.org1.example.com", TLS: tlsPath, Users: root,
		Channel: "mychannel", Chaincode: "basic", UserCount: 2, SignatureScheme: "mldsa44",
	})
	if err != nil {
		t.Fatalf("connectPilotUsers PQ failed: %v", err)
	}
	for _, u := range users {
		u.Gateway.Close()
		if !u.IsPQ || u.SignatureScheme != "mldsa44" || u.HashAlgorithm != "NONE" {
			t.Fatalf("unexpected PQ user metadata: %+v", u)
		}
	}
	conn.Close()
}

func TestAppAndCryptoModeValidation(t *testing.T) {
	for _, app := range []string{"", "asset-transfer", "payment", "channel", "fair-exchange", "auction"} {
		if err := validateAppMode(app); err != nil {
			t.Fatalf("valid app %q rejected: %v", app, err)
		}
	}
	if err := validateAppMode("unknown-app"); err == nil {
		t.Fatal("invalid app accepted")
	}
	if defaultChaincodeForApp("asset-transfer", "") != "basic" ||
		defaultChaincodeForApp("payment", "") != "paymentexchange" ||
		defaultChaincodeForApp("channel", "") != "paymentexchange" ||
		defaultChaincodeForApp("fair-exchange", "") != "paymentexchange" ||
		defaultChaincodeForApp("auction", "") != "auction" ||
		defaultChaincodeForApp("payment", "custom") != "custom" {
		t.Fatal("unexpected default chaincode mapping")
	}

	for _, mode := range []string{"", "baseline-classical", "pq-unaggregated", "pq-aggregated", "pq-aggregated-peer-registry"} {
		if err := validateCryptoMode(mode); err != nil {
			t.Fatalf("valid crypto mode %q rejected: %v", mode, err)
		}
	}
	if err := validateCryptoMode("pq-magic"); err == nil {
		t.Fatal("invalid crypto mode accepted")
	}
	if m, err := resolveCryptoMode("", true); err != nil || m != "pq-unaggregated" {
		t.Fatalf("expected pq-unaggregated, got %q, %v", m, err)
	}
	if m, err := resolveCryptoMode("", false); err != nil || m != "baseline-classical" {
		t.Fatalf("expected baseline-classical, got %q, %v", m, err)
	}

	for raw, want := range map[string]string{
		"ML-DSA-44":          "mldsa44",
		"mldsa65":            "mldsa65",
		"slh-dsa-shake-256f": "slh-dsa-shake-256f",
		"falcon512":          "falcon512",
		"ecdsa":              "ecdsa-p256",
	} {
		got, err := normalizeSignatureScheme(raw)
		if err != nil || got != want {
			t.Fatalf("normalizeSignatureScheme(%q) = (%q, %v), want %q", raw, got, err, want)
		}
	}
	if _, err := normalizeSignatureScheme("rsa1024"); err == nil {
		t.Fatal("unsupported signature scheme accepted")
	}

	base := scaleOptions{pilotOptions: pilotOptions{UserCount: 2, App: "auction"}, TransfersPerUser: 1, TPS: 1, MaxInFlight: 2}
	if err := base.validate(); err == nil {
		t.Fatal("auction with 2 users must be rejected")
	}
	base.UserCount = 3
	base.CryptoMode = "pq-aggregated-peer-registry"
	base.SignatureScheme = "mldsa65"
	if err := base.validate(); err != nil {
		t.Fatalf("valid auction scaleOptions rejected: %v", err)
	}
}

func TestBlockMetricsAggregationAndTimingOverwrite(t *testing.T) {
	b := newBlockMetricsTracker()
	t0 := time.Date(2026, 11, 30, 12, 0, 0, 0, time.UTC)

	// Two commits in block 10, one in block 11 (+1.5s), one in block 13 (+3.0s -> 1.5s/block).
	b.RecordCommit(10, t0.Add(500*time.Millisecond), 1200, 3400, 4600)
	b.RecordCommit(10, t0.Add(600*time.Millisecond), 1400, 3600, 5000)
	b.RecordCommit(11, t0.Add(2000*time.Millisecond), 1300, 3500, 4800)
	b.RecordCommit(13, t0.Add(5000*time.Millisecond), 1500, 3700, 5200)

	b.RecordBlockEvent(10, t0.Add(450*time.Millisecond), 12000, 2)
	b.RecordBlockEvent(11, t0.Add(1950*time.Millisecond), 7000, 1)
	b.RecordBlockEvent(13, t0.Add(4950*time.Millisecond), 7200, 1)

	summary := b.Summary()
	if summary.BlockCount != 3 || summary.BlockEventsObserved != 3 {
		t.Fatalf("unexpected block counts: %+v", summary)
	}
	if summary.BlockSizeBytes.Total != 26200 || summary.BlockSizeBytes.Min != 7000 || summary.BlockSizeBytes.Max != 12000 {
		t.Fatalf("unexpected block size stats: %+v", summary.BlockSizeBytes)
	}
	if summary.TxSizeBytes.ProposalBytes.Total != 5400 || summary.TxSizeBytes.TxBytes.Total != 19600 {
		t.Fatalf("unexpected tx size stats: %+v", summary.TxSizeBytes)
	}
	if summary.BlockCreationLatencySeconds.Count != 2 || summary.BlockCreationLatencySeconds.Mean != 1.5 {
		t.Fatalf("unexpected block creation latency: %+v", summary.BlockCreationLatencySeconds)
	}

	// Verify overwriteJSON leaves timing.json as a single valid JSON document even when buffered.
	dir := t.TempDir()
	files, err := openPilotFiles(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer files.close()
	files.buffer()
	if err := files.overwriteJSON("timing.json", map[string]any{"measurement_start": t0}); err != nil {
		t.Fatal(err)
	}
	if err := files.overwriteJSON("timing.json", map[string]any{"measurement_start": t0, "block_metrics": summary}); err != nil {
		t.Fatal(err)
	}
	if err := files.flush(); err != nil {
		t.Fatal(err)
	}
	raw, err := os.ReadFile(filepath.Join(dir, "timing.json"))
	if err != nil {
		t.Fatal(err)
	}
	var parsed map[string]any
	if err := json.Unmarshal(raw, &parsed); err != nil {
		t.Fatalf("timing.json invalid JSON after overwrite: %v\n%s", err, raw)
	}
	if _, ok := parsed["block_metrics"]; !ok {
		t.Fatalf("missing block_metrics in timing.json: %s", raw)
	}
}

func TestWorkflowTrackerAndPayWordChain(t *testing.T) {
	chain := payWordChain("wf-001", 10)
	if len(chain) != 11 {
		t.Fatalf("expected 11 PayWord elements, got %d", len(chain))
	}
	cur := chain[5]
	for i := 0; i < 5; i++ {
		cur = sha256HexString(cur)
	}
	if cur != chain[0] {
		t.Fatalf("PayWord chain mismatch: SHA256^5(w_5)=%s != w_0=%s", cur, chain[0])
	}

	t0 := time.Now().UTC()
	wt := newWorkflowTracker(appChannel, 4)
	wt.Record(workflowOutcome{WorkflowID: "wf-1", Slot: 0, App: appChannel, FinishedAt: t0.Add(2 * time.Second), ElapsedSeconds: 0.4, Steps: 3, Successful: true, Verified: true})
	wt.Record(workflowOutcome{WorkflowID: "wf-2", Slot: 1, App: appChannel, FinishedAt: t0.Add(4 * time.Second), ElapsedSeconds: 0.8, Steps: 3, Successful: true, Verified: true})
	wt.Record(workflowOutcome{WorkflowID: "wf-3", Slot: 2, App: appChannel, FinishedAt: t0.Add(12 * time.Second), ElapsedSeconds: 1.2, Steps: 3, Successful: false})
	summary := wt.Summary(10, 12, t0.Add(10*time.Second))
	if summary.WorkflowsCompleted != 2 || summary.WorkflowsFailed != 1 || summary.WorkflowsVerified != 2 {
		t.Fatalf("unexpected workflow summary: %+v", summary)
	}
	if summary.MeasurementWorkflowsPerS != 0.2 || summary.WorkflowLatencySeconds.P95 != 0.8 {
		t.Fatalf("unexpected workflow rate/latency: %+v", summary)
	}

	// Verify submitMeasured writes matching attempt metadata even on proposal construction failure.
	dir := t.TempDir()
	files, err := openPilotFiles(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer files.close()
	c, _ := submitMeasured(t.Context(), files, nil, "run1", "run1-wf-000000-s00", "run1-wf-000000", "Pay", "ref1", 0, pilotUser{Name: "User1", Fingerprint: "fp1"}, t0, t0, []string{"acct2", "1", "ref1"})
	if c.Category != "not_submitted" || c.WorkflowID != "run1-wf-000000" || c.WorkflowStep != "Pay" {
		t.Fatalf("unexpected submitMeasured commit: %+v", c)
	}
	raw, err := os.ReadFile(filepath.Join(dir, "attempts.jsonl"))
	if err != nil || !strings.Contains(string(raw), `"attempt_id":"run1-wf-000000-s00"`) {
		t.Fatalf("attempts.jsonl missing expected record: %q, %v", raw, err)
	}
}

func TestTwoPartyValidationAndSummary(t *testing.T) {
	opts := twoPartyOptions{pilotOptions: pilotOptions{App: "all"}, Rounds: 3}
	if err := opts.validate(); err != nil {
		t.Fatalf("valid twoPartyOptions rejected: %v", err)
	}
	wfs, err := resolveTwoPartyWorkflows("all", "htlc")
	if err != nil || len(wfs) != 5 {
		t.Fatalf("expected 5 workflows for 'all', got %v, %v", wfs, err)
	}
	opts.Rounds = 0
	if opts.validate() == nil {
		t.Fatal("rounds=0 must be rejected")
	}

	steps := []twoPartyStepRecord{
		{Phase: "setup", Function: "ConnectGateways", Kind: "setup", TotalSeconds: 0.1},
		{Phase: "setup", Chaincode: "paymentexchange", Function: "Register", Kind: "setup", TotalSeconds: 2.0, Successful: true, TxBytes: 4000},
		{Phase: "workload", Workflow: "channel", Round: 1, Chaincode: "paymentexchange", Function: "OpenChannel", Kind: "tx", EndorseSeconds: 0.05, SubmitSeconds: 0.02, CommitSeconds: 1.95, TotalSeconds: 2.02, TxBytes: 5100, Successful: true},
		{Phase: "workload", Workflow: "channel", Round: 1, Chaincode: "paymentexchange", Function: "Channel", Kind: "query", TotalSeconds: 0.01, Successful: true},
	}
	wfsRec := []twoPartyWorkflowRecord{
		{Workflow: "channel", Round: 1, TotalSeconds: 6.1, TxCount: 3, ValidTxCount: 3, Verified: true},
	}
	funcStats, wfStats := summarizeTwoParty(steps, wfsRec)
	if len(funcStats) != 3 || len(wfStats) != 1 {
		t.Fatalf("unexpected summary counts: funcs=%d wfs=%d", len(funcStats), len(wfStats))
	}
	if wfStats[0].ValidCount != 1 || wfStats[0].Total.Mean != 6.1 {
		t.Fatalf("unexpected workflow aggregate: %+v", wfStats[0])
	}
	if got := twoPartyMinBalance([]string{"asset-transfer", "payment", "channel", "fair-exchange-htlc", "fair-exchange-dvp"}, 2); got != 50 {
		t.Fatalf("unexpected all-workflow min balance: %d", got)
	}
	if from, to, amt, ok := twoPartyRebalancePlan(8, 386, 50); !ok || from != 1 || to != 0 || amt != 189 {
		t.Fatalf("unexpected rebalance plan: from=%d to=%d amt=%d ok=%v", from, to, amt, ok)
	}
	if _, _, _, ok := twoPartyRebalancePlan(197, 197, 50); ok {
		t.Fatal("balanced wallets should not trigger rebalance")
	}
}
