// Copyright 2021 IBM All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Gateway connection and classical signing adapted from application-gateway-go.
package main

import (
	"crypto/x509"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
)

type asset struct {
	ID             string `json:"ID"`
	Color          string `json:"Color"`
	Size           int    `json:"Size"`
	Owner          string `json:"Owner"`
	AppraisedValue int    `json:"AppraisedValue"`
}

type outcome struct {
	Function         string `json:"function"`
	TransactionID    string `json:"transaction_id,omitempty"`
	ValidationCode   string `json:"validation_code,omitempty"`
	BlockNumber      uint64 `json:"block_number"`
	Successful       bool   `json:"successful"`
	ProposalBytes    int64  `json:"proposal_bytes,omitempty"`
	EndorsementBytes int64  `json:"endorsement_bytes,omitempty"`
	TxBytes          int64  `json:"tx_bytes,omitempty"`
}

type evidence struct {
	RunID              string          `json:"run_id"`
	StartedAt          string          `json:"started_at_utc"`
	FinishedAt         string          `json:"finished_at_utc"`
	Endpoint           string          `json:"gateway_endpoint"`
	Peer               string          `json:"gateway_peer"`
	Channel            string          `json:"channel"`
	Chaincode          string          `json:"chaincode"`
	MSPID              string          `json:"msp_id"`
	App                string          `json:"app,omitempty"`
	CryptoMode         string          `json:"crypto_mode,omitempty"`
	SignatureScheme    string          `json:"signature_scheme,omitempty"`
	HashAlgorithm      string          `json:"hash_algorithm,omitempty"`
	IsPQ               bool            `json:"is_pq,omitempty"`
	CertificateSHA256  string          `json:"signer_certificate_sha256"`
	Setup              outcome         `json:"setup"`
	Transfer           outcome         `json:"transfer"`
	Expected           asset           `json:"expected_final_state"`
	ReadResponse       json.RawMessage `json:"read_response,omitempty"`
	FinalStateVerified bool            `json:"final_state_verified"`
	Error              string          `json:"error,omitempty"`
}

func main() {
	org := "../../test-network/organizations/peerOrganizations/org1.example.com"
	endpoint := flag.String("endpoint", "localhost:7051", "Gateway endpoint (host.docker.internal:7051 inside dev container)")
	peer := flag.String("peer", "peer0.org1.example.com", "TLS server name")
	cert := flag.String("cert", org+"/users/User1@org1.example.com/msp/signcerts", "certificate file or directory containing exactly one file")
	key := flag.String("key", org+"/users/User1@org1.example.com/msp/keystore", "private key file or directory containing exactly one file")
	tls := flag.String("tls-cert", org+"/peers/peer0.org1.example.com/tls/ca.crt", "peer TLS root certificate")
	runID := flag.String("run-id", "a-"+time.Now().UTC().Format("20060102T150405.000000000Z"), "unique run identifier")
	channel := flag.String("channel", "mychannel", "channel")
	chaincode := flag.String("chaincode", "", "chaincode (default: basic for asset-transfer, paymentexchange for payment/channel/fair-exchange, auction for auction)")
	output := flag.String("output", "", "new evidence file (smoke) or directory (scale); defaults under results/<run-id>")
	mode := flag.String("mode", "smoke", "smoke, pilot (Milestone B), scale (user comparison), or two-party (sequential 2-party timing)")
	users := flag.String("users", org+"/users", "directory containing the User1 through UserN MSP directories")
	userCount := flag.Int("user-count", 5, "distinct signing identities in scale mode")
	perUser := flag.Int("transfers-per-user", 5, "independent assets/transfers per identity in scale mode")
	rounds := flag.Int("rounds", 3, "sequential workflow repetitions per app in two-party mode")
	tps := flag.Float64("tps", 5, "aggregate scheduled transfers/second in scale mode")
	inFlight := flag.Int("max-in-flight", 64, "maximum concurrent transfers in scale mode")
	buffered := flag.Bool("buffered-evidence", false, "buffer evidence during scale runs; flush and sync before success")
	setupConcurrency := flag.Int("setup-concurrency", 0, "setup workers in scale mode; 0 inherits max-in-flight")
	networkProfile := flag.String("network-profile", "unshaped", "declared externally applied profile; runtime evidence must verify shaping")
	app := flag.String("app", appAssetTransfer, "application workload: asset-transfer, payment, channel, fair-exchange, auction (or 'all' in two-party mode)")
	cryptoMode := flag.String("crypto-mode", "", "architecture/crypto mode: baseline-classical, pq-unaggregated, pq-aggregated, pq-aggregated-peer-registry")
	signatureScheme := flag.String("signature-scheme", "", "expected/declared signature scheme (auto-detected if omitted), e.g. ecdsa-p256, mldsa44, mldsa65, mldsa87, slh-dsa-*, falcon512")
	blockEvents := flag.Bool("block-events", true, "enable Network.BlockEvents observer during scale runs for block size/latency metrics")
	adminCert := flag.String("admin-cert", "", "optional Org1 admin certificate file/directory for payment/channel/fair-exchange supply setup")
	adminKey := flag.String("admin-key", "", "optional Org1 admin private key file/directory for payment/channel/fair-exchange supply setup")
	fairExchangeFlow := flag.String("fair-exchange-flow", "htlc", "fair-exchange workflow variant: htlc (LockSwap->ClaimSwap) or dvp (CreateAsset->OpenOffer->AcceptOffer)")
	flag.Parse()

	if *runID == "" || filepath.Base(*runID) != *runID || *runID == "." || *runID == ".." {
		fmt.Fprintln(os.Stderr, "run-id must be a nonempty filename component")
		os.Exit(1)
	}
	if err := validateCryptoMode(*cryptoMode); err != nil {
		fatal(err)
	}
	if _, err := normalizeSignatureScheme(*signatureScheme); err != nil {
		fatal(err)
	}
	resolvedFlow, err := validateFairExchangeFlow(*fairExchangeFlow)
	if err != nil {
		fatal(err)
	}

	if *mode == "two-party" {
		opts := twoPartyOptions{
			pilotOptions: pilotOptions{
				RunID:           *runID,
				Endpoint:        *endpoint,
				Peer:            *peer,
				TLS:             *tls,
				Users:           *users,
				Channel:         *channel,
				Chaincode:       *chaincode,
				UserCount:       2,
				App:             *app,
				CryptoMode:      *cryptoMode,
				SignatureScheme: *signatureScheme,
				AdminCert:       *adminCert,
				AdminKey:        *adminKey,
				BlockEvents:     *blockEvents,
			},
			Rounds:           *rounds,
			OutputDir:        *output,
			NetworkProfile:   *networkProfile,
			FairExchangeFlow: resolvedFlow,
		}
		if err := runTwoParty(opts); err != nil {
			fatal(err)
		}
		return
	}

	resolvedApp, err := resolveAppMode(*app)
	if err != nil {
		fatal(err)
	}
	resolvedChaincode := defaultChaincodeForApp(resolvedApp, *chaincode)

	baseOpts := pilotOptions{
		RunID:           *runID,
		Endpoint:        *endpoint,
		Peer:            *peer,
		TLS:             *tls,
		Users:           *users,
		Channel:         *channel,
		Chaincode:       resolvedChaincode,
		UserCount:       *userCount,
		App:             resolvedApp,
		CryptoMode:      *cryptoMode,
		SignatureScheme: *signatureScheme,
		AdminCert:       *adminCert,
		AdminKey:        *adminKey,
		BlockEvents:     *blockEvents,
	}

	if *mode == "scale" {
		opts := scaleOptions{
			pilotOptions:     baseOpts,
			TransfersPerUser: *perUser,
			TPS:              *tps,
			MaxInFlight:      *inFlight,
			OutputDir:        *output,
			NetworkProfile:   *networkProfile,
			BufferedEvidence: *buffered,
			SetupConcurrency: *setupConcurrency,
			FairExchangeFlow: resolvedFlow,
		}
		if err := runScale(opts); err != nil {
			fatal(err)
		}
		return
	}
	if *mode == "pilot" {
		if *output != "" {
			fatal(fmt.Errorf("pilot writes a results/<run-id> directory; omit -output"))
		}
		if resolvedApp != appAssetTransfer {
			fatal(fmt.Errorf("pilot mode only supports -app asset-transfer; use -mode scale or -mode smoke for %s", resolvedApp))
		}
		if err := runFiveUsers(baseOpts); err != nil {
			fatal(err)
		}
		return
	}
	if *mode != "smoke" {
		fatal(fmt.Errorf("unknown mode %q", *mode))
	}
	if *output == "" {
		*output = filepath.Join("results", *runID, "smoke.json")
	}
	if err := os.MkdirAll(filepath.Dir(*output), 0755); err != nil {
		fatal(err)
	}
	// Reserve the evidence path before sending any transaction. Never overwrite a run.
	file, err := os.OpenFile(*output, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
	if err != nil {
		fatal(err)
	}

	if resolvedApp != appAssetTransfer {
		baseOpts.UserCount = max(*userCount, 2)
		if resolvedApp == appAuction && baseOpts.UserCount < 3 {
			baseOpts.UserCount = 3
		}
		report, runErr := runWorkflowSmoke(baseOpts, resolvedFlow)
		if report == nil {
			report = map[string]any{
				"run_id":           *runID,
				"app":              resolvedApp,
				"gateway_endpoint": *endpoint,
				"channel":          *channel,
				"chaincode":        resolvedChaincode,
			}
		}
		report["finished_at_utc"] = time.Now().UTC().Format(time.RFC3339Nano)
		if runErr != nil {
			report["error"] = runErr.Error()
		}
		encoder := json.NewEncoder(file)
		encoder.SetIndent("", "  ")
		writeErr := encoder.Encode(report)
		closeErr := file.Close()
		if writeErr != nil {
			fatal(writeErr)
		}
		if closeErr != nil {
			fatal(closeErr)
		}
		fmt.Println("Evidence:", *output)
		if runErr != nil {
			fatal(runErr)
		}
		fmt.Printf("PASS: %s smoke workflow verified\n", resolvedApp)
		return
	}

	record := evidence{
		RunID: *runID, StartedAt: time.Now().UTC().Format(time.RFC3339Nano),
		Endpoint: *endpoint, Peer: *peer, Channel: *channel, Chaincode: resolvedChaincode, MSPID: "Org1MSP",
		App: resolvedApp,
		Expected: asset{ID: *runID + "-smoke", Color: "blue", Size: 5, Owner: "User2", AppraisedValue: 100},
	}
	runErr := run(&record, *cert, *key, *tls, *signatureScheme, *cryptoMode)
	record.FinishedAt = time.Now().UTC().Format(time.RFC3339Nano)
	if runErr != nil {
		record.Error = runErr.Error()
	}
	encoder := json.NewEncoder(file)
	encoder.SetIndent("", "  ")
	writeErr := encoder.Encode(record)
	closeErr := file.Close()
	if writeErr != nil {
		fatal(writeErr)
	}
	if closeErr != nil {
		fatal(closeErr)
	}
	fmt.Println("Evidence:", *output)
	if runErr != nil {
		fatal(runErr)
	}
	fmt.Printf("PASS: transfer %s VALID in block %d; %s now belongs to User2\n", record.Transfer.TransactionID, record.Transfer.BlockNumber, record.Expected.ID)
}

func fatal(err error) { fmt.Fprintln(os.Stderr, err); os.Exit(1) }

func readSingleFile(name string) ([]byte, error) {
	info, err := os.Stat(name)
	if err != nil {
		return nil, err
	}
	if !info.IsDir() {
		return os.ReadFile(name)
	}
	entries, err := os.ReadDir(name)
	if err != nil {
		return nil, err
	}
	if len(entries) != 1 || entries[0].IsDir() {
		return nil, fmt.Errorf("%s must contain exactly one file", name)
	}
	return os.ReadFile(filepath.Join(name, entries[0].Name()))
}

func run(record *evidence, certPath, keyPath, tlsPath, requestedScheme, requestedMode string) error {
	certPEM, err := readSingleFile(certPath)
	if err != nil {
		return err
	}
	keyPEM, err := readSingleFile(keyPath)
	if err != nil {
		return err
	}
	mat, err := loadSigningMaterial(record.MSPID, certPEM, keyPEM, requestedScheme)
	if err != nil {
		return err
	}
	resolvedMode, err := resolveCryptoMode(requestedMode, mat.IsPQ)
	if err != nil {
		return err
	}
	record.CertificateSHA256 = mat.Fingerprint
	record.CryptoMode = resolvedMode
	record.SignatureScheme = mat.Scheme
	record.HashAlgorithm = mat.HashName
	record.IsPQ = mat.IsPQ

	tlsPEM, err := os.ReadFile(tlsPath)
	if err != nil {
		return err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(tlsPEM) {
		return fmt.Errorf("no TLS root certificate in %s", tlsPath)
	}
	conn, err := grpc.NewClient(record.Endpoint, grpc.WithTransportCredentials(credentials.NewClientTLSFromCert(pool, record.Peer)))
	if err != nil {
		return err
	}
	defer conn.Close()
	gw, err := client.Connect(mat.Identity, client.WithSign(mat.Sign), client.WithHash(mat.Hash), client.WithClientConnection(conn),
		client.WithEvaluateTimeout(15*time.Second), client.WithEndorseTimeout(30*time.Second),
		client.WithSubmitTimeout(15*time.Second), client.WithCommitStatusTimeout(time.Minute))
	if err != nil {
		return err
	}
	defer gw.Close()
	contract := gw.GetNetwork(record.Channel).GetContract(record.Chaincode)
	if err := submit(contract, &record.Setup, "CreateAsset", record.Expected.ID, "blue", "5", "User1", "100"); err != nil {
		return fmt.Errorf("setup: %w", err)
	}
	if err := submit(contract, &record.Transfer, "TransferAsset", record.Expected.ID, "User2"); err != nil {
		return fmt.Errorf("transfer: %w", err)
	}
	// The test network has exactly one Org1 peer, which is also this Gateway.
	response, err := contract.Evaluate("ReadAsset", client.WithArguments(record.Expected.ID), client.WithEndorsingOrganizations("Org1MSP"))
	if err != nil {
		return fmt.Errorf("final query: %w", err)
	}
	if !json.Valid(response) {
		return fmt.Errorf("ReadAsset returned invalid JSON: %q", response)
	}
	record.ReadResponse = response
	var actual asset
	if err := json.Unmarshal(response, &actual); err != nil {
		return err
	}
	if actual != record.Expected {
		return fmt.Errorf("final state mismatch: got %+v, expected %+v", actual, record.Expected)
	}
	record.FinalStateVerified = true
	return nil
}

func submit(contract *client.Contract, result *outcome, function string, args ...string) error {
	result.Function = function
	// Retain the transaction ID even if submission or commit status later fails.
	proposal, err := contract.NewProposal(function, client.WithArguments(args...))
	if err != nil {
		return err
	}
	result.TransactionID = proposal.TransactionID()
	transaction, err := proposal.Endorse()
	if b, bErr := proposal.Bytes(); bErr == nil {
		result.ProposalBytes = int64(len(b))
	}
	if err != nil {
		return err
	}
	if b, bErr := transaction.Bytes(); bErr == nil {
		result.EndorsementBytes = int64(len(b))
	}
	commit, err := transaction.Submit()
	if b, bErr := transaction.Bytes(); bErr == nil {
		result.TxBytes = int64(len(b))
	}
	if err != nil {
		return err
	}
	status, err := commit.Status()
	if err != nil {
		return fmt.Errorf("commit outcome unknown for %s: %w", result.TransactionID, err)
	}
	result.ValidationCode = status.Code.String()
	result.BlockNumber = status.BlockNumber
	result.Successful = status.Successful
	if !status.Successful {
		return fmt.Errorf("%s validated as %s", status.TransactionID, status.Code)
	}
	return nil
}
