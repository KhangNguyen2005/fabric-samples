// SPDX-License-Identifier: Apache-2.0
package main

import (
	"bytes"
	"crypto"
	"crypto/ecdsa"
	"crypto/ed25519"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/pem"
	"fmt"
	"strings"

	"github.com/hyperledger/fabric-gateway/pkg/hash"
	"github.com/hyperledger/fabric-gateway/pkg/identity"
	"github.com/hyperledger/fabric-lib-go/bccsp/pq"
)

const (
	cryptoModeBaselineClassical        = "baseline-classical"
	cryptoModePQUnaggregated           = "pq-unaggregated"
	cryptoModePQAggregated             = "pq-aggregated"
	cryptoModePQAggregatedPeerRegistry = "pq-aggregated-peer-registry"
)

var validCryptoModes = map[string]bool{
	cryptoModeBaselineClassical:        true,
	cryptoModePQUnaggregated:           true,
	cryptoModePQAggregated:             true,
	cryptoModePQAggregatedPeerRegistry: true,
}

var signatureSchemeAliases = map[string]string{
	"ecdsa":              "ecdsa-p256",
	"ecdsa-p256":         "ecdsa-p256",
	"ecdsa_p256":         "ecdsa-p256",
	"p256":               "ecdsa-p256",
	"ecdsa-p384":         "ecdsa-p384",
	"ecdsa_p384":         "ecdsa-p384",
	"p384":               "ecdsa-p384",
	"ecdsa-p521":         "ecdsa-p521",
	"ed25519":            "ed25519",
	"mldsa44":            "mldsa44",
	"ml-dsa-44":          "mldsa44",
	"mldsa65":            "mldsa65",
	"ml-dsa-65":          "mldsa65",
	"mldsa87":            "mldsa87",
	"ml-dsa-87":          "mldsa87",
	"slh-dsa-sha2-128s":  "slh-dsa-sha2-128s",
	"slh-dsa-sha2-128f":  "slh-dsa-sha2-128f",
	"slh-dsa-sha2-192s":  "slh-dsa-sha2-192s",
	"slh-dsa-sha2-192f":  "slh-dsa-sha2-192f",
	"slh-dsa-sha2-256s":  "slh-dsa-sha2-256s",
	"slh-dsa-sha2-256f":  "slh-dsa-sha2-256f",
	"slh-dsa-shake-128s": "slh-dsa-shake-128s",
	"slh-dsa-shake-128f": "slh-dsa-shake-128f",
	"slh-dsa-shake-192s": "slh-dsa-shake-192s",
	"slh-dsa-shake-192f": "slh-dsa-shake-192f",
	"slh-dsa-shake-256s": "slh-dsa-shake-256s",
	"slh-dsa-shake-256f": "slh-dsa-shake-256f",
	"falcon512":          "falcon512",
	"falcon-512":         "falcon512",
	"falcon1024":         "falcon1024",
	"falcon-1024":        "falcon1024",
	"falcon-padded-512":  "falcon-padded-512",
	"falcon-padded-1024": "falcon-padded-1024",
}

type signingMaterial struct {
	Identity       *identity.X509Identity
	Certificate    *x509.Certificate
	Sign           identity.Sign
	Hash           hash.Hash
	Scheme         string
	HashName       string
	IsPQ           bool
	Fingerprint    string
	PublicKeyBytes []byte
}

func validateCryptoMode(mode string) error {
	if mode == "" {
		return nil
	}
	if !validCryptoModes[mode] {
		return fmt.Errorf("unsupported -crypto-mode %q (expected one of: baseline-classical, pq-unaggregated, pq-aggregated, pq-aggregated-peer-registry)", mode)
	}
	return nil
}

func resolveCryptoMode(mode string, isPQ bool) (string, error) {
	if mode == "" {
		if isPQ {
			return cryptoModePQUnaggregated, nil
		}
		return cryptoModeBaselineClassical, nil
	}
	if err := validateCryptoMode(mode); err != nil {
		return "", err
	}
	return mode, nil
}

func normalizeSignatureScheme(raw string) (string, error) {
	trimmed := strings.ToLower(strings.TrimSpace(raw))
	if trimmed == "" || trimmed == "auto" {
		return "", nil
	}
	if canonical, ok := signatureSchemeAliases[trimmed]; ok {
		return canonical, nil
	}
	if alg, ok := pq.Lookup(trimmed); ok {
		return strings.ToLower(alg.Name), nil
	}
	return "", fmt.Errorf("unsupported -signature-scheme %q", raw)
}

func parseClassicalPrivateKey(keyPEM []byte) (crypto.PrivateKey, error) {
	key, err := identity.PrivateKeyFromPEM(keyPEM)
	if err == nil {
		return key, nil
	}
	block, rest := pem.Decode(keyPEM)
	if block != nil && len(bytes.TrimSpace(rest)) == 0 && block.Type == "EC PRIVATE KEY" {
		if ecKey, ecErr := x509.ParseECPrivateKey(block.Bytes); ecErr == nil {
			return ecKey, nil
		}
	}
	return nil, err
}

func classicalSchemeAndHash(key crypto.PrivateKey) (string, hash.Hash, string, error) {
	switch k := key.(type) {
	case *ecdsa.PrivateKey:
		switch k.Curve {
		case elliptic.P384():
			return "ecdsa-p384", hash.SHA384, "SHA384", nil
		case elliptic.P521():
			return "ecdsa-p521", hash.SHA256, "SHA256", nil
		default:
			return "ecdsa-p256", hash.SHA256, "SHA256", nil
		}
	case ed25519.PrivateKey:
		return "ed25519", hash.NONE, "NONE", nil
	default:
		return "", nil, "", fmt.Errorf("unsupported classical private key type %T", key)
	}
}

func loadSigningMaterial(mspID string, certPEM, keyPEM []byte, requestedScheme string) (*signingMaterial, error) {
	expectedScheme, err := normalizeSignatureScheme(requestedScheme)
	if err != nil {
		return nil, err
	}
	cert, err := identity.CertificateFromPEM(certPEM)
	if err != nil {
		return nil, err
	}
	digest := sha256.Sum256(cert.Raw)
	fingerprint := hex.EncodeToString(digest[:])
	id, err := identity.NewX509Identity(mspID, cert)
	if err != nil {
		return nil, err
	}

	// Inspect subjectAltPublicKeyInfo (OID 2.5.29.72) first and fail closed on malformed PQ extensions.
	pqName, pqPub, isPQ, err := pq.AlternatePublicKey(cert)
	if err != nil {
		return nil, fmt.Errorf("invalid PQ enrollment certificate: %w", err)
	}
	if isPQ {
		detectedScheme, normErr := normalizeSignatureScheme(pqName)
		if normErr != nil {
			detectedScheme = strings.ToLower(pqName)
		}
		if expectedScheme != "" && expectedScheme != detectedScheme {
			return nil, fmt.Errorf("certificate PQ signature scheme %q does not match requested -signature-scheme %q", detectedScheme, expectedScheme)
		}
		pqSigner, found, err := pq.PrivateKeyFromPEM(cert, keyPEM)
		if err != nil {
			return nil, fmt.Errorf("load PQ private key: %w", err)
		}
		if !found || pqSigner == nil {
			return nil, fmt.Errorf("certificate declares PQ scheme %q but no matching PQ private key was loaded", detectedScheme)
		}
		signFn := func(message []byte) ([]byte, error) {
			// Pure PQ schemes require the full message (hash.NONE) and empty crypto.Hash(0) opts.
			return pqSigner.Sign(rand.Reader, message, crypto.Hash(0))
		}
		return &signingMaterial{
			Identity:       id,
			Certificate:    cert,
			Sign:           signFn,
			Hash:           hash.NONE,
			Scheme:         detectedScheme,
			HashName:       "NONE",
			IsPQ:           true,
			Fingerprint:    fingerprint,
			PublicKeyBytes: pqPub,
		}, nil
	}

	key, err := parseClassicalPrivateKey(keyPEM)
	if err != nil {
		return nil, err
	}
	signer, ok := key.(crypto.Signer)
	if !ok {
		return nil, fmt.Errorf("private key does not expose its public key")
	}
	keyPublic, err := x509.MarshalPKIXPublicKey(signer.Public())
	if err != nil {
		return nil, err
	}
	certPublic, err := x509.MarshalPKIXPublicKey(cert.PublicKey)
	if err != nil {
		return nil, err
	}
	if !bytes.Equal(keyPublic, certPublic) {
		return nil, fmt.Errorf("private key does not match certificate")
	}
	detectedScheme, hashFn, hashName, err := classicalSchemeAndHash(key)
	if err != nil {
		return nil, err
	}
	if expectedScheme != "" && expectedScheme != detectedScheme {
		return nil, fmt.Errorf("certificate signature scheme %q does not match requested -signature-scheme %q", detectedScheme, expectedScheme)
	}
	signFn, err := identity.NewPrivateKeySign(key)
	if err != nil {
		return nil, err
	}
	return &signingMaterial{
		Identity:       id,
		Certificate:    cert,
		Sign:           signFn,
		Hash:           hashFn,
		Scheme:         detectedScheme,
		HashName:       hashName,
		IsPQ:           false,
		Fingerprint:    fingerprint,
		PublicKeyBytes: certPublic,
	}, nil
}
