// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"crypto"
	"crypto/sha256"
	"crypto/x509"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
	"github.com/hyperledger/fabric-gateway/pkg/hash"
	"github.com/hyperledger/fabric-gateway/pkg/identity"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/status"
)

const pilotSlots = 25
const pilotInterval = 5 * time.Second
const pilotWindow = 125 * time.Second
const pilotDrain = 60 * time.Second

type pilotOptions struct {
	RunID     string        `json:"run_id"`
	Endpoint  string        `json:"gateway_endpoint"`
	Peer      string        `json:"gateway_peer"`
	TLS       string        `json:"tls_root_path"`
	Users     string        `json:"users_path"`
	Channel   string        `json:"channel"`
	Chaincode string        `json:"chaincode"`
	UserCount int           `json:"user_count,omitempty"`
	Metrics   *trafficMeter `json:"-"`
}

type pilotUser struct {
	Name            string           `json:"name"`
	MSPID           string           `json:"msp_id"`
	Fingerprint     string           `json:"certificate_sha256"`
	CertificatePath string           `json:"certificate_path"`
	KeyPath         string           `json:"key_path"`
	Gateway         *client.Gateway  `json:"-"`
	Contract        *client.Contract `json:"-"`
}

type pilotAttempt struct {
	RunID          string    `json:"run_id"`
	Slot           int       `json:"slot"`
	AttemptID      string    `json:"attempt_id"`
	User           string    `json:"user"`
	Fingerprint    string    `json:"certificate_sha256"`
	AssetID        string    `json:"asset_id"`
	Function       string    `json:"function"`
	Arguments      []string  `json:"arguments"`
	ScheduledAt    time.Time `json:"scheduled_at"`
	StartedAt      time.Time `json:"started_at"`
	StartedSeconds float64   `json:"started_seconds"`
	TransactionID  string    `json:"transaction_id,omitempty"`
}

type pilotCommit struct {
	AttemptID       string    `json:"attempt_id"`
	TransactionID   string    `json:"transaction_id,omitempty"`
	Category        string    `json:"category"`
	Stage           string    `json:"stage"`
	Observation     string    `json:"observation"`
	ValidationCode  string    `json:"validation_code,omitempty"`
	BlockNumber     uint64    `json:"block_number,omitempty"`
	ObservedAt      time.Time `json:"observed_at"`
	ObservedSeconds float64   `json:"observed_seconds"`
	ElapsedSeconds  float64   `json:"elapsed_seconds"`
	Error           string    `json:"error,omitempty"`
	ErrorCode       string    `json:"error_code,omitempty"`
	RPCBytes        *rpcBytes `json:"rpc_bytes,omitempty"`
	commit          *client.Commit
}

type pilotState struct {
	Slot      int       `json:"slot"`
	AssetID   string    `json:"asset_id"`
	Expected  *asset    `json:"expected"`
	Actual    *asset    `json:"actual"`
	Peer      string    `json:"query_peer"`
	CheckedAt time.Time `json:"checked_at"`
	Match     bool      `json:"match"`
	Error     string    `json:"error,omitempty"`
}

type pilotFiles struct{ files map[string]*os.File }

func (f *pilotFiles) write(name string, value any) error {
	if err := json.NewEncoder(f.files[name]).Encode(value); err != nil {
		return err
	}
	return f.files[name].Sync()
}

func openPilotFiles(dir string) (*pilotFiles, error) {
	if err := os.MkdirAll(dir, 0755); err != nil {
		return nil, err
	}
	f := &pilotFiles{files: map[string]*os.File{}}
	for _, name := range []string{"run.lock", "manifest.json", "setup.jsonl", "attempts.jsonl", "commits.jsonl", "missed.jsonl", "state.jsonl", "timing.json"} {
		file, err := os.OpenFile(filepath.Join(dir, name), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
		if err != nil {
			f.close()
			return nil, err
		}
		f.files[name] = file
	}
	return f, nil
}

func (f *pilotFiles) close() {
	for _, file := range f.files {
		file.Close()
	}
}

func pilotAsset(run string, slot int, transferred bool) asset {
	u := slot%5 + 1
	owner := fmt.Sprintf("User%d", u)
	if transferred {
		owner = fmt.Sprintf("User%d", u%5+1)
	}
	return asset{ID: fmt.Sprintf("%s-u%d-a%d", run, u, slot/5), Color: "blue", Size: 5, Owner: owner, AppraisedValue: 100}
}

func connectPilotUsers(opts pilotOptions) ([]pilotUser, *grpc.ClientConn, error) {
	pem, err := os.ReadFile(opts.TLS)
	if err != nil {
		return nil, nil, err
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pem) {
		return nil, nil, fmt.Errorf("no TLS root in %s", opts.TLS)
	}
	connectionOptions := []grpc.DialOption{grpc.WithTransportCredentials(credentials.NewClientTLSFromCert(pool, opts.Peer))}
	if opts.Metrics != nil {
		connectionOptions = append(connectionOptions, grpc.WithStatsHandler(opts.Metrics), grpc.WithContextDialer(opts.Metrics.dial))
	}
	conn, err := grpc.NewClient(opts.Endpoint, connectionOptions...)
	if err != nil {
		return nil, nil, err
	}
	users := []pilotUser{}
	seen := map[string]bool{}
	count := opts.UserCount
	if count == 0 {
		count = 5
	}
	for i := 1; i <= count; i++ {
		u := pilotUser{Name: fmt.Sprintf("User%d", i), MSPID: "Org1MSP"}
		msp := filepath.Join(opts.Users, u.Name+"@org1.example.com", "msp")
		u.CertificatePath, u.KeyPath = filepath.Join(msp, "signcerts"), filepath.Join(msp, "keystore")
		if err := connectPilotUser(&u, conn, opts, seen); err != nil {
			for _, previous := range users {
				previous.Gateway.Close()
			}
			conn.Close()
			return nil, nil, fmt.Errorf("%s: %w", u.Name, err)
		}
		users = append(users, u)
	}
	return users, conn, nil
}

func connectPilotUser(u *pilotUser, conn *grpc.ClientConn, opts pilotOptions, seen map[string]bool) error {
	pem, err := readSingleFile(u.CertificatePath)
	if err != nil {
		return err
	}
	cert, err := identity.CertificateFromPEM(pem)
	if err != nil {
		return err
	}
	digest := sha256.Sum256(cert.Raw)
	u.Fingerprint = hex.EncodeToString(digest[:])
	if seen[u.Fingerprint] {
		return fmt.Errorf("duplicate signing certificate %s", u.Fingerprint)
	}
	seen[u.Fingerprint] = true
	id, err := identity.NewX509Identity(u.MSPID, cert)
	if err != nil {
		return err
	}
	keyPEM, err := readSingleFile(u.KeyPath)
	if err != nil {
		return err
	}
	key, err := identity.PrivateKeyFromPEM(keyPEM)
	if err != nil {
		return err
	}
	signer, ok := key.(crypto.Signer)
	if !ok {
		return fmt.Errorf("private key does not expose its public key")
	}
	keyPublic, err := x509.MarshalPKIXPublicKey(signer.Public())
	if err != nil {
		return err
	}
	certPublic, err := x509.MarshalPKIXPublicKey(cert.PublicKey)
	if err != nil {
		return err
	}
	if string(keyPublic) != string(certPublic) {
		return fmt.Errorf("private key does not match certificate")
	}
	sign, err := identity.NewPrivateKeySign(key)
	if err != nil {
		return err
	}
	u.Gateway, err = client.Connect(id, client.WithSign(sign), client.WithHash(hash.SHA256), client.WithClientConnection(conn),
		client.WithEvaluateTimeout(15*time.Second), client.WithEndorseTimeout(30*time.Second),
		client.WithSubmitTimeout(15*time.Second), client.WithCommitStatusTimeout(60*time.Second))
	if err != nil {
		return err
	}
	u.Contract = u.Gateway.GetNetwork(opts.Channel).GetContract(opts.Chaincode)
	return nil
}

func queryPilotState(user pilotUser, expected asset, peer string) pilotState {
	s := pilotState{AssetID: expected.ID, Expected: &expected, Peer: peer}
	data, err := user.Contract.Evaluate("ReadAsset", client.WithArguments(expected.ID), client.WithEndorsingOrganizations(user.MSPID))
	s.CheckedAt = time.Now().UTC()
	if err == nil {
		var actual asset
		err = json.Unmarshal(data, &actual)
		if err == nil {
			s.Actual, s.Match = &actual, actual == expected
		}
	}
	if err != nil {
		s.Error = err.Error()
	}
	return s
}

func boundedContext(parent context.Context, limit time.Duration) (context.Context, context.CancelFunc) {
	return context.WithTimeout(parent, limit)
}

func transferPilot(ctx context.Context, proposal *client.Proposal, a pilotAttempt, started, t0 time.Time, proposalErr error) pilotCommit {
	r := pilotCommit{AttemptID: a.AttemptID, TransactionID: a.TransactionID, Category: "not_submitted", Stage: "proposal", Observation: "initial"}
	finish := func(err error) pilotCommit {
		now := time.Now()
		r.ObservedAt, r.ObservedSeconds, r.ElapsedSeconds = now.UTC(), now.Sub(t0).Seconds(), now.Sub(started).Seconds()
		if err != nil {
			r.Error, r.ErrorCode = err.Error(), status.Code(err).String()
		}
		return r
	}
	if proposalErr != nil {
		return finish(proposalErr)
	}
	r.Stage = "endorsement"
	endorseCtx, cancel := boundedContext(ctx, 30*time.Second)
	transaction, err := proposal.EndorseWithContext(endorseCtx)
	cancel()
	if err != nil {
		return finish(err)
	}
	r.Stage, r.Category = "submit", "unresolved"
	submitCtx, cancel := boundedContext(ctx, 15*time.Second)
	r.commit, err = transaction.SubmitWithContext(submitCtx)
	cancel()
	if err != nil {
		return finish(err)
	}
	r.Stage = "commit_status"
	commitCtx, cancel := boundedContext(ctx, 60*time.Second)
	commitStatus, err := r.commit.StatusWithContext(commitCtx)
	cancel()
	if err != nil {
		return finish(err)
	}
	r.ValidationCode, r.BlockNumber, r.Category = commitStatus.Code.String(), commitStatus.BlockNumber, "invalid"
	if commitStatus.Successful {
		r.Category = "valid"
	}
	return finish(nil)
}

func runFiveUsers(opts pilotOptions) error {
	dir := filepath.Join("results", opts.RunID)
	files, err := openPilotFiles(dir)
	if err != nil {
		return err
	}
	defer files.close()
	users, conn, err := connectPilotUsers(opts)
	if err != nil {
		return err
	}
	defer conn.Close()
	defer func() {
		for _, user := range users {
			user.Gateway.Close()
		}
	}()
	build, _ := debug.ReadBuildInfo()
	manifest := map[string]any{
		"config": opts, "created_at": time.Now().UTC(), "identities": users, "build": build,
		"os": runtime.GOOS, "arch": runtime.GOARCH, "logical_cpus": runtime.NumCPU(),
		"scenario":        "classical ECDSA/SHA-256 asset-transfer pilot; PQ fork unused",
		"scheduled_slots": pilotSlots, "slot_seconds": pilotInterval.Seconds(), "measurement_seconds": pilotWindow.Seconds(), "drain_seconds": pilotDrain.Seconds(),
		"max_in_flight": 1, "write_retries": 0, "network_shaping": false,
		"topology":           map[string]int{"organizations": 2, "peers": 2, "raft_orderers": 1},
		"endorsement_policy": "AND('Org1MSP.peer','Org2MSP.peer')", "database": "LevelDB",
		"timeouts_seconds": map[string]int{"evaluate": 15, "endorse": 30, "submit": 15, "commit_status": 60},
		"exclusions":       []string{"connections", "25 setup creates and state checks", "final state checks"},
		"limitations":      []string{"Owner is a label; recipient does not countersign", "client-observed completion time is not ledger commit time", "25 samples do not establish tail performance"},
	}
	if err := files.write("manifest.json", manifest); err != nil {
		return err
	}
	for slot := 0; slot < pilotSlots; slot++ {
		expected := pilotAsset(opts.RunID, slot, false)
		var result outcome
		err := submit(users[slot%5].Contract, &result, "CreateAsset", expected.ID, "blue", "5", expected.Owner, "100")
		setup := map[string]any{"slot": slot, "user": users[slot%5].Name, "certificate_sha256": users[slot%5].Fingerprint, "commit": result}
		if err != nil {
			setup["error"] = err.Error()
		}
		if writeErr := files.write("setup.jsonl", setup); writeErr != nil {
			return writeErr
		}
		if err != nil {
			return fmt.Errorf("setup slot %d: %w", slot, err)
		}
		check := queryPilotState(users[slot%5], expected, opts.Peer)
		if err := files.write("setup.jsonl", map[string]any{"slot": slot, "state": check}); err != nil {
			return err
		}
		if !check.Match {
			return fmt.Errorf("setup state mismatch at slot %d: %s", slot, check.Error)
		}
	}
	fmt.Println("Setup verified: 25 assets; five distinct signing certificates. Starting 125-second schedule.")
	t0 := time.Now()
	ctx, cancel := context.WithDeadline(context.Background(), t0.Add(pilotWindow+pilotDrain))
	defer cancel()
	if err := files.write("timing.json", map[string]any{"measurement_start": t0.UTC(), "measurement_end": t0.Add(pilotWindow).UTC(), "drain_deadline": t0.Add(pilotWindow + pilotDrain).UTC()}); err != nil {
		return err
	}
	results := make(chan pilotCommit, 1)
	final := map[int]pilotCommit{}
	busy, blocked, activeSlot := false, false, -1
	consume := func(r pilotCommit) error {
		busy = false
		final[activeSlot] = r
		blocked = r.Category == "unresolved"
		fmt.Printf("slot %d: %s %s\n", activeSlot, r.Category, r.TransactionID)
		return files.write("commits.jsonl", r)
	}
	for slot := 0; slot < pilotSlots; slot++ {
		timer := time.NewTimer(time.Until(t0.Add(time.Duration(slot) * pilotInterval)))
	waitSlot:
		for {
			select {
			case r := <-results:
				if err := consume(r); err != nil {
					timer.Stop()
					return err
				}
			case <-timer.C:
				break waitSlot
			}
		}
		// Consume a completion already available at the slot boundary before deciding.
		select {
		case r := <-results:
			if err := consume(r); err != nil {
				return err
			}
		default:
		}
		if busy || blocked || time.Since(t0) >= pilotWindow || time.Since(t0) >= time.Duration(slot+1)*pilotInterval {
			reason := "previous_request_in_flight"
			if blocked {
				reason = "previous_commit_unresolved"
			}
			if !busy && !blocked {
				reason = "slot_expired"
			}
			if err := files.write("missed.jsonl", map[string]any{"slot": slot, "scheduled_at": t0.Add(time.Duration(slot) * pilotInterval).UTC(), "observed_at": time.Now().UTC(), "reason": reason}); err != nil {
				return err
			}
			continue
		}
		started := time.Now()
		expected := pilotAsset(opts.RunID, slot, true)
		a := pilotAttempt{RunID: opts.RunID, Slot: slot, AttemptID: fmt.Sprintf("%s-%02d", opts.RunID, slot), User: users[slot%5].Name, Fingerprint: users[slot%5].Fingerprint,
			AssetID: expected.ID, Function: "TransferAsset", Arguments: []string{expected.ID, expected.Owner}, ScheduledAt: t0.Add(time.Duration(slot) * pilotInterval).UTC(), StartedAt: started.UTC(), StartedSeconds: started.Sub(t0).Seconds()}
		proposal, proposalErr := users[slot%5].Contract.NewProposal(a.Function, client.WithArguments(a.Arguments...))
		if proposalErr == nil {
			a.TransactionID = proposal.TransactionID()
		}
		if err := files.write("attempts.jsonl", a); err != nil {
			return err
		}
		busy, activeSlot = true, slot
		go func() { results <- transferPilot(ctx, proposal, a, started, t0, proposalErr) }()
	}
	// Keep the complete fixed window, even if the last transfer completes early.
	windowEnd := time.NewTimer(time.Until(t0.Add(pilotWindow)))
	for waiting := true; waiting; {
		select {
		case r := <-results:
			if err := consume(r); err != nil {
				windowEnd.Stop()
				return err
			}
		case <-windowEnd.C:
			waiting = false
		}
	}
	if busy {
		if err := consume(<-results); err != nil {
			return err
		}
	}
	for slot, r := range final {
		if r.Category != "unresolved" || r.commit == nil || ctx.Err() != nil {
			continue
		}
		s, err := r.commit.StatusWithContext(ctx)
		now := time.Now()
		r.Observation, r.ObservedAt, r.ObservedSeconds = "reconciled", now.UTC(), now.Sub(t0).Seconds()
		if err == nil {
			r.Category, r.ValidationCode, r.BlockNumber = "invalid", s.Code.String(), s.BlockNumber
			if s.Successful {
				r.Category = "valid"
			}
			r.Error, r.ErrorCode = "", ""
		} else {
			r.Error, r.ErrorCode = err.Error(), status.Code(err).String()
		}
		final[slot] = r
		if err := files.write("commits.jsonl", r); err != nil {
			return err
		}
	}
	valid, matching := 0, 0
	for slot := 0; slot < pilotSlots; slot++ {
		r, attempted := final[slot]
		if r.Category == "valid" {
			valid++
		}
		expected := pilotAsset(opts.RunID, slot, r.Category == "valid")
		check := queryPilotState(users[slot%5], expected, opts.Peer)
		check.Slot = slot
		if attempted && r.Category == "unresolved" {
			check.Expected, check.Match = nil, false
			check.Error = "unresolved transaction; state does not establish commit history"
		}
		if err := files.write("state.jsonl", check); err != nil {
			return err
		}
		if check.Match {
			matching++
		}
	}
	fmt.Printf("Pilot evidence: %s; %d attempts, %d valid, %d/25 states match\n", dir, len(final), valid, matching)
	if len(final) != pilotSlots || valid != pilotSlots || matching != pilotSlots {
		return fmt.Errorf("pilot acceptance failed; reconcile retained evidence")
	}
	return nil
}
