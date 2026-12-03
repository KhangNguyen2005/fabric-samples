// SPDX-License-Identifier: Apache-2.0
package main

import (
	"bufio"
	"context"
	"crypto/x509"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"runtime"
	"runtime/debug"
	"sync"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/grpc/status"
)

const pilotSlots = 25
const pilotInterval = 5 * time.Second
const pilotWindow = 125 * time.Second
const pilotDrain = 60 * time.Second

type pilotOptions struct {
	RunID           string        `json:"run_id"`
	Endpoint        string        `json:"gateway_endpoint"`
	Peer            string        `json:"gateway_peer"`
	TLS             string        `json:"tls_root_path"`
	Users           string        `json:"users_path"`
	Channel         string        `json:"channel"`
	Chaincode       string        `json:"chaincode"`
	UserCount       int           `json:"user_count,omitempty"`
	App             string        `json:"app,omitempty"`
	CryptoMode      string        `json:"crypto_mode,omitempty"`
	SignatureScheme string        `json:"signature_scheme,omitempty"`
	AdminCert       string        `json:"admin_cert_path,omitempty"`
	AdminKey        string        `json:"admin_key_path,omitempty"`
	BlockEvents     bool          `json:"block_events,omitempty"`
	Metrics         *trafficMeter `json:"-"`
}

type pilotUser struct {
	Name            string           `json:"name"`
	MSPID           string           `json:"msp_id"`
	Fingerprint     string           `json:"certificate_sha256"`
	SignatureScheme string           `json:"signature_scheme,omitempty"`
	HashAlgorithm   string           `json:"hash_algorithm,omitempty"`
	IsPQ            bool             `json:"is_pq,omitempty"`
	CertificatePath string           `json:"certificate_path"`
	KeyPath         string           `json:"key_path"`
	AccountID       string           `json:"account_id,omitempty"`
	ClientID        string           `json:"client_id,omitempty"`
	Gateway         *client.Gateway  `json:"-"`
	Contract        *client.Contract `json:"-"`
	Material        *signingMaterial `json:"-"`
}

func (u pilotUser) SchemeOrDefault() string {
	if u.SignatureScheme != "" {
		return u.SignatureScheme
	}
	return "ecdsa-p256"
}

type pilotAttempt struct {
	RunID          string    `json:"run_id"`
	Slot           int       `json:"slot"`
	AttemptID      string    `json:"attempt_id"`
	WorkflowID     string    `json:"workflow_id,omitempty"`
	WorkflowStep   string    `json:"workflow_step,omitempty"`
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
	AttemptID        string    `json:"attempt_id"`
	WorkflowID       string    `json:"workflow_id,omitempty"`
	WorkflowStep     string    `json:"workflow_step,omitempty"`
	TransactionID    string    `json:"transaction_id,omitempty"`
	Category         string    `json:"category"`
	Stage            string    `json:"stage"`
	Observation      string    `json:"observation"`
	ValidationCode   string    `json:"validation_code,omitempty"`
	BlockNumber      uint64    `json:"block_number,omitempty"`
	ObservedAt       time.Time `json:"observed_at"`
	ObservedSeconds  float64   `json:"observed_seconds"`
	ElapsedSeconds   float64   `json:"elapsed_seconds"`
	EndorseSeconds   float64   `json:"endorse_seconds,omitempty"`
	SubmitSeconds    float64   `json:"submit_seconds,omitempty"`
	CommitSeconds    float64   `json:"commit_seconds,omitempty"`
	ProposalBytes    int64     `json:"proposal_bytes,omitempty"`
	EndorsementBytes int64     `json:"endorsement_bytes,omitempty"`
	TxBytes          int64     `json:"tx_bytes,omitempty"`
	Error            string    `json:"error,omitempty"`
	ErrorCode        string    `json:"error_code,omitempty"`
	RPCBytes         *rpcBytes `json:"rpc_bytes,omitempty"`
	commit           *client.Commit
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

type pilotFiles struct {
	mu      sync.Mutex
	files   map[string]*os.File
	buffers map[string]*bufio.Writer
}

// Capacity runs buffer evidence to avoid a disk fsync for every scheduled RPC.
// A completed run still flushes and syncs all evidence before returning success.
func (f *pilotFiles) buffer() {
	f.mu.Lock()
	defer f.mu.Unlock()
	f.buffers = map[string]*bufio.Writer{}
	for name, file := range f.files {
		f.buffers[name] = bufio.NewWriterSize(file, 256*1024)
	}
}

func (f *pilotFiles) flush() error {
	f.mu.Lock()
	defer f.mu.Unlock()
	for name, file := range f.files {
		if buffer := f.buffers[name]; buffer != nil {
			if err := buffer.Flush(); err != nil {
				return err
			}
		}
		if err := file.Sync(); err != nil {
			return err
		}
	}
	return nil
}

func (f *pilotFiles) write(name string, value any) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	if buffer := f.buffers[name]; buffer != nil {
		return json.NewEncoder(buffer).Encode(value)
	}
	if err := json.NewEncoder(f.files[name]).Encode(value); err != nil {
		return err
	}
	return f.files[name].Sync()
}

// overwriteJSON rewrites a single-document JSON artifact (such as timing.json) cleanly
// at the end of a run while discarding any prior buffered or written content.
func (f *pilotFiles) overwriteJSON(name string, value any) error {
	f.mu.Lock()
	defer f.mu.Unlock()
	file := f.files[name]
	if file == nil {
		return fmt.Errorf("file %s is not open", name)
	}
	if buffer := f.buffers[name]; buffer != nil {
		if err := buffer.Flush(); err != nil {
			return err
		}
	}
	if err := file.Truncate(0); err != nil {
		return err
	}
	if _, err := file.Seek(0, 0); err != nil {
		return err
	}
	if err := json.NewEncoder(file).Encode(value); err != nil {
		return err
	}
	if f.buffers[name] != nil {
		f.buffers[name].Reset(file)
	}
	return file.Sync()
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
	_ = f.flush()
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
	certPEM, err := readSingleFile(u.CertificatePath)
	if err != nil {
		return err
	}
	keyPEM, err := readSingleFile(u.KeyPath)
	if err != nil {
		return err
	}
	mat, err := loadSigningMaterial(u.MSPID, certPEM, keyPEM, opts.SignatureScheme)
	if err != nil {
		return err
	}
	u.Fingerprint = mat.Fingerprint
	u.SignatureScheme = mat.Scheme
	u.HashAlgorithm = mat.HashName
	u.IsPQ = mat.IsPQ
	u.Material = mat
	if seen[u.Fingerprint] {
		return fmt.Errorf("duplicate signing certificate %s", u.Fingerprint)
	}
	seen[u.Fingerprint] = true
	u.Gateway, err = client.Connect(
		mat.Identity,
		client.WithSign(mat.Sign),
		client.WithHash(mat.Hash),
		client.WithClientConnection(conn),
		client.WithEvaluateTimeout(15*time.Second),
		client.WithEndorseTimeout(30*time.Second),
		client.WithSubmitTimeout(15*time.Second),
		client.WithCommitStatusTimeout(60*time.Second),
	)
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

func executeProposal(ctx context.Context, proposal *client.Proposal, a pilotAttempt, started, t0 time.Time, proposalErr error) (pilotCommit, []byte) {
	r := pilotCommit{AttemptID: a.AttemptID, TransactionID: a.TransactionID, Category: "not_submitted", Stage: "proposal", Observation: "initial"}
	finish := func(err error, res []byte) (pilotCommit, []byte) {
		now := time.Now()
		r.ObservedAt, r.ObservedSeconds, r.ElapsedSeconds = now.UTC(), now.Sub(t0).Seconds(), now.Sub(started).Seconds()
		if err != nil {
			r.Error, r.ErrorCode = err.Error(), status.Code(err).String()
		}
		return r, res
	}
	if proposalErr != nil {
		return finish(proposalErr, nil)
	}
	r.Stage = "endorsement"
	endorseStart := time.Now()
	endorseCtx, cancel := boundedContext(ctx, 30*time.Second)
	transaction, err := proposal.EndorseWithContext(endorseCtx)
	cancel()
	r.EndorseSeconds = time.Since(endorseStart).Seconds()
	if b, bErr := proposal.Bytes(); bErr == nil {
		r.ProposalBytes = int64(len(b))
	}
	if err != nil {
		return finish(err, nil)
	}
	if b, bErr := transaction.Bytes(); bErr == nil {
		r.EndorsementBytes = int64(len(b))
	}
	txResult := transaction.Result()
	r.Stage, r.Category = "submit", "unresolved"
	submitStart := time.Now()
	submitCtx, cancel := boundedContext(ctx, 15*time.Second)
	r.commit, err = transaction.SubmitWithContext(submitCtx)
	cancel()
	r.SubmitSeconds = time.Since(submitStart).Seconds()
	if b, bErr := transaction.Bytes(); bErr == nil {
		r.TxBytes = int64(len(b))
	}
	if err != nil {
		return finish(err, txResult)
	}
	r.Stage = "commit_status"
	commitStart := time.Now()
	commitCtx, cancel := boundedContext(ctx, 60*time.Second)
	commitStatus, err := r.commit.StatusWithContext(commitCtx)
	cancel()
	r.CommitSeconds = time.Since(commitStart).Seconds()
	if err != nil {
		return finish(err, txResult)
	}
	r.ValidationCode, r.BlockNumber, r.Category = commitStatus.Code.String(), commitStatus.BlockNumber, "invalid"
	if commitStatus.Successful {
		r.Category = "valid"
	}
	return finish(nil, txResult)
}

func transferPilot(ctx context.Context, proposal *client.Proposal, a pilotAttempt, started, t0 time.Time, proposalErr error) pilotCommit {
	r, _ := executeProposal(ctx, proposal, a, started, t0, proposalErr)
	return r
}

func summarizeIdentityCrypto(users []pilotUser, requestedMode string) (string, string) {
	if len(users) == 0 {
		mode, _ := resolveCryptoMode(requestedMode, false)
		return mode, ""
	}
	mode, _ := resolveCryptoMode(requestedMode, users[0].IsPQ)
	return mode, users[0].SchemeOrDefault()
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
	cryptoMode, scheme := summarizeIdentityCrypto(users, opts.CryptoMode)
	appMode, err := resolveAppMode(opts.App)
	if err != nil {
		return err
	}
	build, _ := debug.ReadBuildInfo()
	scenario := fmt.Sprintf("%s %s (%s) pilot", cryptoMode, scheme, appMode)
	manifest := map[string]any{
		"config": opts, "created_at": time.Now().UTC(), "identities": users, "build": build,
		"os": runtime.GOOS, "arch": runtime.GOARCH, "logical_cpus": runtime.NumCPU(),
		"app": appMode, "crypto_mode": cryptoMode, "signature_scheme": scheme,
		"scenario":        scenario,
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
	blocks := newBlockMetricsTracker()
	workflows := newWorkflowTracker(appMode, pilotSlots)
	t0 := time.Now()
	ctx, cancel := context.WithDeadline(context.Background(), t0.Add(pilotWindow+pilotDrain))
	defer cancel()
	if err := files.overwriteJSON("timing.json", map[string]any{"measurement_start": t0.UTC(), "measurement_end": t0.Add(pilotWindow).UTC(), "drain_deadline": t0.Add(pilotWindow + pilotDrain).UTC()}); err != nil {
		return err
	}
	results := make(chan pilotCommit, 1)
	final := map[int]pilotCommit{}
	busy, blocked, activeSlot := false, false, -1
	consume := func(r pilotCommit) error {
		busy = false
		final[activeSlot] = r
		blocked = r.Category == "unresolved"
		blocks.RecordCommit(r.BlockNumber, r.ObservedAt, r.ProposalBytes, r.EndorsementBytes, r.TxBytes)
		if r.Category == "valid" || r.Category == "invalid" {
			workflows.Record(workflowOutcome{
				WorkflowID:     r.AttemptID,
				Slot:           activeSlot,
				App:            appMode,
				FinishedAt:     r.ObservedAt,
				ElapsedSeconds: r.ElapsedSeconds,
				Steps:          1,
				Successful:     r.Category == "valid",
				Verified:       r.Category == "valid",
			})
		}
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
		blocks.RecordCommit(r.BlockNumber, r.ObservedAt, 0, 0, 0)
		if err := files.write("commits.jsonl", r); err != nil {
			return err
		}
	}
	if err := files.overwriteJSON("timing.json", map[string]any{
		"measurement_start": t0.UTC(),
		"measurement_end":   t0.Add(pilotWindow).UTC(),
		"drain_deadline":    t0.Add(pilotWindow + pilotDrain).UTC(),
		"app":               appMode,
		"crypto_mode":       cryptoMode,
		"signature_scheme":  scheme,
		"block_metrics":     blocks.Summary(),
		"workflow_metrics":  workflows.Summary(pilotWindow.Seconds(), time.Since(t0).Seconds(), t0.Add(pilotWindow)),
	}); err != nil {
		return err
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
