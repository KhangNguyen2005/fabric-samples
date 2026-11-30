// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"path/filepath"
	"runtime/debug"
	"sync"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
	"google.golang.org/grpc/status"
)

type scaleOptions struct {
	pilotOptions
	TransfersPerUser int     `json:"transfers_per_user"`
	TPS              float64 `json:"target_total_tps"`
	MaxInFlight      int     `json:"max_in_flight"`
	OutputDir        string  `json:"output_directory,omitempty"`
	NetworkProfile   string  `json:"network_profile,omitempty"`
	BufferedEvidence bool    `json:"buffered_evidence"`
	SetupConcurrency int     `json:"setup_concurrency,omitempty"`
	FairExchangeFlow string  `json:"fair_exchange_flow,omitempty"`
}

func (o scaleOptions) validate() error {
	if err := validateAppMode(o.App); err != nil {
		return err
	}
	if err := validateCryptoMode(o.CryptoMode); err != nil {
		return err
	}
	if _, err := normalizeSignatureScheme(o.SignatureScheme); err != nil {
		return err
	}
	if _, err := validateFairExchangeFlow(o.FairExchangeFlow); err != nil {
		return err
	}
	app, err := resolveAppMode(o.App)
	if err != nil {
		return err
	}
	if o.UserCount < 2 || o.UserCount > 1000 || o.TransfersPerUser < 1 {
		return fmt.Errorf("user-count must be 2..1000; transfers-per-user must be positive")
	}
	if app == appAuction && o.UserCount < 3 {
		return fmt.Errorf("auction workload requires user-count >= 3 (seller + at least 2 bidders)")
	}
	if o.TransfersPerUser > int(^uint(0)>>1)/o.UserCount {
		return fmt.Errorf("total transfers exceed integer representation")
	}
	if math.IsNaN(o.TPS) || math.IsInf(o.TPS, 0) || o.TPS <= 0 {
		return fmt.Errorf("tps must be finite and positive")
	}
	if o.TPS > float64(time.Second) {
		return fmt.Errorf("tps exceeds the scheduler's one-nanosecond clock resolution")
	}
	if o.MaxInFlight < 1 {
		return fmt.Errorf("max-in-flight must be positive")
	}
	if o.SetupConcurrency < 0 || o.SetupConcurrency > 10000 {
		return fmt.Errorf("setup-concurrency must be 0 (inherit max-in-flight) or 1..10000")
	}
	if float64(o.UserCount*o.TransfersPerUser)/o.TPS > 24*60*60 {
		return fmt.Errorf("measurement window exceeds 24 hours")
	}
	return nil
}

func scaleAsset(run string, slot, users int, transferred bool) asset {
	u := slot%users + 1
	owner := u
	if transferred {
		owner = u%users + 1
	}
	return asset{ID: fmt.Sprintf("%s-u%d-a%d", run, u, slot/users), Color: "blue", Size: 5, Owner: fmt.Sprintf("User%d", owner), AppraisedValue: 100}
}

func writeScaleJSON(path string, value any) error {
	file, err := os.OpenFile(path, os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	encoder := json.NewEncoder(file)
	encoder.SetIndent("", "  ")
	writeErr := encoder.Encode(value)
	closeErr := file.Close()
	if writeErr != nil {
		return writeErr
	}
	return closeErr
}

// Setup is parallel but completely excluded from transfer latency and byte counters.
func setupScale(o scaleOptions, users []pilotUser, files *pilotFiles) error {
	type setupResult struct {
		slot   int
		commit outcome
		state  pilotState
		err    error
	}
	jobs := make(chan int)
	concurrency := o.SetupConcurrency
	if concurrency == 0 {
		concurrency = o.MaxInFlight
	}
	results := make(chan setupResult, concurrency)
	workers := min(concurrency, o.UserCount*o.TransfersPerUser)
	var wg sync.WaitGroup
	for i := 0; i < workers; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for slot := range jobs {
				expected := scaleAsset(o.RunID, slot, o.UserCount, false)
				r := setupResult{slot: slot}
				u := users[slot%o.UserCount]
				r.err = submit(u.Contract, &r.commit, "CreateAsset", expected.ID, "blue", "5", expected.Owner, "100")
				if r.err == nil {
					r.state = queryPilotState(u, expected, o.Peer)
					r.state.Slot = slot
				}
				results <- r
			}
		}()
	}
	go func() {
		for slot := 0; slot < o.UserCount*o.TransfersPerUser; slot++ {
			jobs <- slot
		}
		close(jobs)
		wg.Wait()
		close(results)
	}()
	var firstErr error
	for r := range results {
		u := users[r.slot%o.UserCount]
		entry := map[string]any{"slot": r.slot, "user": u.Name, "certificate_sha256": u.Fingerprint, "commit": r.commit}
		if r.err != nil {
			entry["error"] = r.err.Error()
		}
		if err := files.write("setup.jsonl", entry); err != nil && firstErr == nil {
			firstErr = err
		}
		if r.err == nil {
			if err := files.write("setup.jsonl", map[string]any{"slot": r.slot, "state": r.state}); err != nil && firstErr == nil {
				firstErr = err
			}
			if !r.state.Match && firstErr == nil {
				firstErr = fmt.Errorf("initial state mismatch: slot %d", r.slot)
			}
		} else if firstErr == nil {
			firstErr = fmt.Errorf("setup slot %d: %w", r.slot, r.err)
		}
	}
	return firstErr
}

func runScale(o scaleOptions) error {
	if err := o.validate(); err != nil {
		return err
	}
	var err error
	o.App, err = resolveAppMode(o.App)
	if err != nil {
		return err
	}
	o.Chaincode = defaultChaincodeForApp(o.App, o.Chaincode)
	o.FairExchangeFlow, err = validateFairExchangeFlow(o.FairExchangeFlow)
	if err != nil {
		return err
	}

	dir := filepath.Join("results", o.RunID)
	if o.OutputDir != "" {
		dir = o.OutputDir
	}
	files, err := openPilotFiles(dir)
	if err != nil {
		return err
	}
	defer files.close()
	if o.BufferedEvidence {
		files.buffer()
	}
	meter := &trafficMeter{}
	o.Metrics = meter
	users, conn, err := connectPilotUsers(o.pilotOptions)
	if err != nil {
		return err
	}
	defer conn.Close()
	defer func() {
		for _, u := range users {
			u.Gateway.Close()
		}
	}()
	cryptoMode, scheme := summarizeIdentityCrypto(users, o.CryptoMode)
	slots := o.UserCount * o.TransfersPerUser
	interval := time.Duration(float64(time.Second) / o.TPS)
	window := time.Duration(float64(time.Second) * float64(slots) / o.TPS)
	build, _ := debug.ReadBuildInfo()
	scenario := fmt.Sprintf("%s %s (%s) user comparison", cryptoMode, scheme, o.App)
	manifest := map[string]any{
		"config": o.pilotOptions, "scale": o, "created_at": time.Now().UTC(), "identities": users, "build": build,
		"app": o.App, "crypto_mode": cryptoMode, "signature_scheme": scheme,
		"scenario":        scenario,
		"scheduled_slots": slots, "slot_seconds": interval.Seconds(), "measurement_seconds": window.Seconds(), "drain_seconds": pilotDrain.Seconds(),
		"max_in_flight": o.MaxInFlight, "write_retries": 0,
		"network_shaping":          o.NetworkProfile != "" && o.NetworkProfile != "unshaped",
		"declared_network_profile": o.NetworkProfile,
		"topology":                 map[string]int{"organizations": 2, "peers": 2, "raft_orderers": 1},
		"endorsement_policy":       "AND('Org1MSP.peer','Org2MSP.peer')",
		"traffic_scope":            "client to Org1 Gateway only; peer/orderer links excluded",
		"transport_bytes":          "TCP payload including TLS and HTTP/2; excludes TCP/IP headers, ACKs, retransmissions",
		"per_transaction_bytes":    "gRPC request/response messages including 5-byte gRPC framing; excludes HTTP/2/TLS",
		"exclusions":               []string{"connections and setup", "final state queries"},
	}
	if err := files.write("manifest.json", manifest); err != nil {
		return err
	}

	blocks := newBlockMetricsTracker()
	if o.App != appAssetTransfer {
		return runWorkflowScale(o, files, meter, blocks, users, conn, cryptoMode, scheme, manifest)
	}

	fmt.Printf("Setup: %d signing identities, %d independent assets\n", o.UserCount, slots)
	if err := setupScale(o, users, files); err != nil {
		return err
	}
	var stopObserver func()
	if o.BlockEvents && len(users) > 0 {
		stopObserver = blocks.StartObserver(context.Background(), o.pilotOptions, users[0].Material)
		defer stopObserver()
	}

	tx0, rx0 := meter.tx.Load(), meter.rx.Load()
	t0 := time.Now()
	ctx, cancel := context.WithDeadline(context.Background(), t0.Add(window+pilotDrain))
	defer cancel()
	if err := files.overwriteJSON("timing.json", map[string]any{"measurement_start": t0.UTC(), "measurement_end": t0.Add(window).UTC(), "drain_deadline": t0.Add(window + pilotDrain).UTC()}); err != nil {
		return err
	}
	fmt.Printf("Measurement: %d transfers at %.3f total TPS, %.3fs, max %d in flight\n", slots, o.TPS, window.Seconds(), o.MaxInFlight)
	results := make(chan pilotCommit, o.MaxInFlight)
	active := map[string]int{}
	final := map[int]pilotCommit{}
	workflows := newWorkflowTracker(o.App, slots)
	blocked := false
	consume := func(r pilotCommit) error {
		slot := active[r.AttemptID]
		delete(active, r.AttemptID)
		b := meter.forAttempt(r.AttemptID)
		r.RPCBytes = &b
		final[slot] = r
		blocks.RecordCommit(r.BlockNumber, r.ObservedAt, r.ProposalBytes, r.EndorsementBytes, r.TxBytes)
		if r.Category == "valid" || r.Category == "invalid" {
			workflows.Record(workflowOutcome{
				WorkflowID:     r.AttemptID,
				Slot:           slot,
				App:            o.App,
				FinishedAt:     r.ObservedAt,
				ElapsedSeconds: r.ElapsedSeconds,
				Steps:          1,
				Successful:     r.Category == "valid",
			})
		} else if r.Category == "not_submitted" {
			workflows.Record(workflowOutcome{
				WorkflowID:     r.AttemptID,
				Slot:           slot,
				App:            o.App,
				FinishedAt:     r.ObservedAt,
				ElapsedSeconds: r.ElapsedSeconds,
				Steps:          1,
				Successful:     false,
				Error:          r.Error,
			})
		}
		if r.Category == "unresolved" {
			blocked = true
		}
		if len(final)%20 == 0 || len(final) == slots {
			fmt.Printf("Completed %d/%d attempts\n", len(final), slots)
		}
		return files.write("commits.jsonl", r)
	}
	waitUntil := func(deadline time.Time) error {
		timer := time.NewTimer(time.Until(deadline))
		defer timer.Stop()
		for {
			select {
			case r := <-results:
				if err := consume(r); err != nil {
					return err
				}
			case <-timer.C:
				return nil
			}
		}
	}
	for slot := 0; slot < slots; slot++ {
		scheduled := t0.Add(time.Duration(slot) * interval)
		if err := waitUntil(scheduled); err != nil {
			return err
		}
		// Drain completions already queued at this slot boundary.
		for len(results) > 0 {
			if err := consume(<-results); err != nil {
				return err
			}
		}
		if blocked || len(active) >= o.MaxInFlight || time.Since(t0) >= time.Duration(slot+1)*interval {
			reason := "in_flight_limit"
			if blocked {
				reason = "unresolved_previous_transaction"
			} else if len(active) < o.MaxInFlight {
				reason = "slot_expired"
			}
			if err := files.write("missed.jsonl", map[string]any{"slot": slot, "scheduled_at": scheduled.UTC(), "observed_at": time.Now().UTC(), "reason": reason}); err != nil {
				return err
			}
			continue
		}
		started := time.Now()
		expected := scaleAsset(o.RunID, slot, o.UserCount, true)
		u := users[slot%o.UserCount]
		a := pilotAttempt{RunID: o.RunID, Slot: slot, AttemptID: fmt.Sprintf("%s-%06d", o.RunID, slot), User: u.Name, Fingerprint: u.Fingerprint,
			AssetID: expected.ID, Function: "TransferAsset", Arguments: []string{expected.ID, expected.Owner}, ScheduledAt: scheduled.UTC(), StartedAt: started.UTC(), StartedSeconds: started.Sub(t0).Seconds()}
		proposal, proposalErr := u.Contract.NewProposal(a.Function, client.WithArguments(a.Arguments...))
		if proposalErr == nil {
			a.TransactionID = proposal.TransactionID()
		}
		if err := files.write("attempts.jsonl", a); err != nil {
			return err
		}
		active[a.AttemptID] = slot
		requestCtx := context.WithValue(ctx, attemptContextKey{}, a.AttemptID)
		go func() { results <- transferPilot(requestCtx, proposal, a, started, t0, proposalErr) }()
	}
	if err := waitUntil(t0.Add(window)); err != nil {
		return err
	}
	txWindow, rxWindow := meter.tx.Load()-tx0, meter.rx.Load()-rx0
	windowObserved := time.Since(t0).Seconds()
	for len(active) > 0 {
		if err := consume(<-results); err != nil {
			return err
		}
	}
	for slot, r := range final {
		if r.Category != "unresolved" || r.commit == nil || ctx.Err() != nil {
			continue
		}
		statusCtx := context.WithValue(ctx, attemptContextKey{}, r.AttemptID)
		s, err := r.commit.StatusWithContext(statusCtx)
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
		b := meter.forAttempt(r.AttemptID)
		r.RPCBytes = &b
		final[slot] = r
		blocks.RecordCommit(r.BlockNumber, r.ObservedAt, 0, 0, 0)
		workflows.Record(workflowOutcome{
			WorkflowID:     r.AttemptID,
			Slot:           slot,
			App:            o.App,
			FinishedAt:     r.ObservedAt,
			ElapsedSeconds: r.ObservedSeconds,
			Steps:          1,
			Successful:     r.Category == "valid",
			Error:          r.Error,
		})
		if err := files.write("commits.jsonl", r); err != nil {
			return err
		}
	}
	if stopObserver != nil {
		stopObserver()
	}
	cohortSeconds := time.Since(t0).Seconds()
	valid, matches := 0, 0
	for slot := 0; slot < slots; slot++ {
		r, attempted := final[slot]
		if r.Category == "valid" {
			valid++
		}
		expected := scaleAsset(o.RunID, slot, o.UserCount, r.Category == "valid")
		check := queryPilotState(users[slot%o.UserCount], expected, o.Peer)
		check.Slot = slot
		if attempted && r.Category == "unresolved" {
			check.Expected, check.Match = nil, false
			check.Error += " unresolved transaction; state cannot establish commit history"
		}
		if check.Match && attempted {
			workflows.MarkVerified(r.AttemptID, true)
		}
		if err := files.write("state.jsonl", check); err != nil {
			return err
		}
		if check.Match {
			matches++
		}
	}
	blockSummary := blocks.Summary()
	wfSummary := workflows.Summary(windowObserved, cohortSeconds, t0.Add(window))
	if err := files.overwriteJSON("timing.json", map[string]any{
		"measurement_start": t0.UTC(),
		"measurement_end":   t0.Add(window).UTC(),
		"drain_deadline":    t0.Add(window + pilotDrain).UTC(),
		"app":               o.App,
		"crypto_mode":       cryptoMode,
		"signature_scheme":  scheme,
		"block_metrics":     blockSummary,
		"workflow_metrics":  wfSummary,
	}); err != nil {
		return err
	}
	traffic := map[string]any{
		"app": o.App, "crypto_mode": cryptoMode, "signature_scheme": scheme,
		"scope": manifest["traffic_scope"], "transport_definition": manifest["transport_bytes"], "per_transaction_definition": manifest["per_transaction_bytes"],
		"measurement_seconds": windowObserved, "measurement_sent_bytes": txWindow, "measurement_received_bytes": rxWindow,
		"cohort_seconds": cohortSeconds, "cohort_sent_bytes": meter.tx.Load() - tx0, "cohort_received_bytes": meter.rx.Load() - rx0,
		"block_metrics":    blockSummary,
		"workflow_metrics": wfSummary,
	}
	if err := writeScaleJSON(filepath.Join(dir, "traffic.json"), traffic); err != nil {
		return err
	}
	fmt.Printf("Result: %d/%d valid transfers, %d/%d matching states; evidence %s\n", valid, slots, matches, slots, dir)
	if err := files.flush(); err != nil {
		return err
	}
	if valid != slots || matches != slots {
		return fmt.Errorf("run incomplete: inspect missed, invalid, and unresolved outcomes")
	}
	return nil
}
