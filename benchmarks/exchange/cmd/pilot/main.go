// Copyright 2021 IBM All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
// Gateway connection and classical signing adapted from application-gateway-go.
package main

import (
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"path/filepath"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
	"github.com/hyperledger/fabric-gateway/pkg/hash"
	"github.com/hyperledger/fabric-gateway/pkg/identity"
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
	Function       string `json:"function"`
	TransactionID  string `json:"transaction_id,omitempty"`
	ValidationCode string `json:"validation_code,omitempty"`
	BlockNumber    uint64 `json:"block_number"`
	Successful     bool   `json:"successful"`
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
	chaincode := flag.String("chaincode", "basic", "chaincode")
	output := flag.String("output", "", "new evidence file (smoke) or directory (scale); defaults under results/<run-id>")
	mode := flag.String("mode", "smoke", "smoke, pilot (Milestone B), or scale (user comparison)")
	users := flag.String("users", org+"/users", "directory containing the User1 through UserN MSP directories")
	userCount := flag.Int("user-count", 5, "distinct signing identities in scale mode")
	perUser := flag.Int("transfers-per-user", 5, "independent assets/transfers per identity in scale mode")
	tps := flag.Float64("tps", 5, "aggregate scheduled transfers/second in scale mode")
	inFlight := flag.Int("max-in-flight", 64, "maximum concurrent transfers in scale mode")
	networkProfile := flag.String("network-profile", "unshaped", "declared externally applied profile; runtime evidence must verify shaping")
	flag.Parse()
	if *runID == "" || filepath.Base(*runID) != *runID || *runID == "." || *runID == ".." {
		fmt.Fprintln(os.Stderr, "run-id must be a nonempty filename component")
		os.Exit(1)
	}
	if *mode == "scale" {
		opts := scaleOptions{pilotOptions: pilotOptions{RunID: *runID, Endpoint: *endpoint, Peer: *peer, TLS: *tls, Users: *users, Channel: *channel, Chaincode: *chaincode, UserCount: *userCount}, TransfersPerUser: *perUser, TPS: *tps, MaxInFlight: *inFlight, OutputDir: *output, NetworkProfile: *networkProfile}
		if err := runScale(opts); err != nil {
			fatal(err)
		}
		return
	}
	if *mode == "pilot" {
		if *output != "" {
			fatal(fmt.Errorf("pilot writes a results/<run-id> directory; omit -output"))
		}
		if err := runFiveUsers(pilotOptions{RunID: *runID, Endpoint: *endpoint, Peer: *peer, TLS: *tls, Users: *users, Channel: *channel, Chaincode: *chaincode}); err != nil {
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
	record := evidence{
		RunID: *runID, StartedAt: time.Now().UTC().Format(time.RFC3339Nano),
		Endpoint: *endpoint, Peer: *peer, Channel: *channel, Chaincode: *chaincode, MSPID: "Org1MSP",
		Expected: asset{ID: *runID + "-smoke", Color: "blue", Size: 5, Owner: "User2", AppraisedValue: 100},
	}
	runErr := run(&record, *cert, *key, *tls)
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

func run(record *evidence, certPath, keyPath, tlsPath string) error {
	certPEM, err := readSingleFile(certPath)
	if err != nil {
		return err
	}
	cert, err := identity.CertificateFromPEM(certPEM)
	if err != nil {
		return err
	}
	digest := sha256.Sum256(cert.Raw)
	record.CertificateSHA256 = hex.EncodeToString(digest[:])
	id, err := identity.NewX509Identity(record.MSPID, cert)
	if err != nil {
		return err
	}
	keyPEM, err := readSingleFile(keyPath)
	if err != nil {
		return err
	}
	key, err := identity.PrivateKeyFromPEM(keyPEM)
	if err != nil {
		return err
	}
	sign, err := identity.NewPrivateKeySign(key)
	if err != nil {
		return err
	}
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
	gw, err := client.Connect(id, client.WithSign(sign), client.WithHash(hash.SHA256), client.WithClientConnection(conn),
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
	if err != nil {
		return err
	}
	commit, err := transaction.Submit()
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
