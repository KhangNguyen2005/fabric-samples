// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
	"google.golang.org/grpc"
)

const (
	appAssetTransfer = "asset-transfer"
	appPayment       = "payment"
	appChannel       = "channel"
	appFairExchange  = "fair-exchange"
	appAuction       = "auction"
)

var validApps = map[string]bool{
	appAssetTransfer: true,
	appPayment:       true,
	appChannel:       true,
	appFairExchange:  true,
	appAuction:       true,
}

func validateAppMode(app string) error {
	if app == "" {
		return nil
	}
	if !validApps[strings.ToLower(strings.TrimSpace(app))] {
		return fmt.Errorf("unsupported -app %q (expected one of: asset-transfer, payment, channel, fair-exchange, auction)", app)
	}
	return nil
}

func resolveAppMode(app string) (string, error) {
	trimmed := strings.ToLower(strings.TrimSpace(app))
	if trimmed == "" {
		return appAssetTransfer, nil
	}
	if err := validateAppMode(trimmed); err != nil {
		return "", err
	}
	return trimmed, nil
}

func defaultChaincodeForApp(app, explicit string) string {
	if explicit != "" {
		return explicit
	}
	switch app {
	case appPayment, appChannel, appFairExchange:
		return "paymentexchange"
	case appAuction:
		return "auction"
	default:
		return "basic"
	}
}

func validateFairExchangeFlow(flow string) (string, error) {
	trimmed := strings.ToLower(strings.TrimSpace(flow))
	if trimmed == "" {
		return "htlc", nil
	}
	if trimmed != "htlc" && trimmed != "dvp" {
		return "", fmt.Errorf("unsupported -fair-exchange-flow %q (expected htlc or dvp)", flow)
	}
	return trimmed, nil
}

type workflowOutcome struct {
	WorkflowID     string    `json:"workflow_id"`
	Slot           int       `json:"slot"`
	App            string    `json:"app"`
	StartedAt      time.Time `json:"started_at"`
	FinishedAt     time.Time `json:"finished_at"`
	ElapsedSeconds float64   `json:"elapsed_seconds"`
	Steps          int       `json:"steps"`
	Successful     bool      `json:"successful"`
	Verified       bool      `json:"verified"`
	Error          string    `json:"error,omitempty"`
}

type workflowSummary struct {
	App                      string       `json:"app"`
	WorkflowsScheduled       int          `json:"workflows_scheduled"`
	WorkflowsCompleted       int          `json:"workflows_completed"`
	WorkflowsFailed          int          `json:"workflows_failed"`
	WorkflowsVerified        int          `json:"workflows_verified"`
	CohortSeconds            float64      `json:"cohort_seconds"`
	WorkflowsPerSecond       float64      `json:"workflows_per_second"`
	MeasurementSeconds       float64      `json:"measurement_seconds,omitempty"`
	MeasurementWorkflowsPerS float64      `json:"measurement_workflows_per_second,omitempty"`
	WorkflowLatencySeconds   floatSummary `json:"workflow_latency_seconds"`
}

type workflowTracker struct {
	mu        sync.Mutex
	app       string
	scheduled int
	outcomes  []workflowOutcome
}

func newWorkflowTracker(app string, scheduled int) *workflowTracker {
	return &workflowTracker{app: app, scheduled: scheduled}
}

func (w *workflowTracker) Record(o workflowOutcome) {
	w.mu.Lock()
	defer w.mu.Unlock()
	w.outcomes = append(w.outcomes, o)
}

func (w *workflowTracker) MarkVerified(workflowID string, verified bool) {
	w.mu.Lock()
	defer w.mu.Unlock()
	for i := range w.outcomes {
		if w.outcomes[i].WorkflowID == workflowID {
			w.outcomes[i].Verified = verified
			return
		}
	}
}

func (w *workflowTracker) Summary(measurementSeconds, cohortSeconds float64, measurementEnd time.Time) workflowSummary {
	w.mu.Lock()
	defer w.mu.Unlock()
	var latencies []float64
	completed, failed, verified, inWindow := 0, 0, 0, 0
	for _, o := range w.outcomes {
		if o.Successful {
			completed++
			latencies = append(latencies, o.ElapsedSeconds)
			if !measurementEnd.IsZero() && !o.FinishedAt.After(measurementEnd) {
				inWindow++
			}
		} else {
			failed++
		}
		if o.Verified {
			verified++
		}
	}
	var wps, mwps float64
	if cohortSeconds > 0 {
		wps = float64(completed) / cohortSeconds
	}
	if measurementSeconds > 0 {
		mwps = float64(inWindow) / measurementSeconds
	}
	return workflowSummary{
		App:                      w.app,
		WorkflowsScheduled:       w.scheduled,
		WorkflowsCompleted:       completed,
		WorkflowsFailed:          failed,
		WorkflowsVerified:        verified,
		CohortSeconds:            cohortSeconds,
		WorkflowsPerSecond:       wps,
		MeasurementSeconds:       measurementSeconds,
		MeasurementWorkflowsPerS: mwps,
		WorkflowLatencySeconds:   summarizeFloats(latencies),
	}
}

func sha256HexString(input string) string {
	sum := sha256.Sum256([]byte(input))
	return hex.EncodeToString(sum[:])
}

// payWordChain generates a PayWord hash chain where w_0 = SHA256^length(w_N),
// matching payment-exchange/index.js (UTF-8 hex input per hash step).
func payWordChain(seed string, length int) []string {
	chain := make([]string, length+1)
	chain[length] = sha256HexString(seed)
	for i := length - 1; i >= 0; i-- {
		chain[i] = sha256HexString(chain[i+1])
	}
	return chain
}

func resolveAdminPaths(opts pilotOptions) (string, string) {
	if opts.AdminCert != "" && opts.AdminKey != "" {
		return opts.AdminCert, opts.AdminKey
	}
	candidates := []string{
		filepath.Join(opts.Users, "Admin@org1.example.com", "msp"),
		filepath.Join(filepath.Dir(opts.Users), "users", "Admin@org1.example.com", "msp"),
	}
	for _, msp := range candidates {
		certDir := filepath.Join(msp, "signcerts")
		keyDir := filepath.Join(msp, "keystore")
		if _, err := os.Stat(certDir); err == nil {
			if _, err := os.Stat(keyDir); err == nil {
				return certDir, keyDir
			}
		}
	}
	return "", ""
}

func connectSingleUser(name, mspID, certPath, keyPath string, conn *grpc.ClientConn, opts pilotOptions) (pilotUser, error) {
	u := pilotUser{
		Name:            name,
		MSPID:           mspID,
		CertificatePath: certPath,
		KeyPath:         keyPath,
	}
	seen := map[string]bool{}
	if err := connectPilotUser(&u, conn, opts, seen); err != nil {
		return pilotUser{}, err
	}
	return u, nil
}

func submitMeasured(ctx context.Context, files *pilotFiles, contract *client.Contract, runID, attemptID, workflowID, step, assetID string, slot int, user pilotUser, t0, scheduled time.Time, args []string, opts ...client.ProposalOption) (pilotCommit, []byte) {
	started := time.Now()
	a := pilotAttempt{
		RunID:          runID,
		AttemptID:      attemptID,
		WorkflowID:     workflowID,
		WorkflowStep:   step,
		Slot:           slot,
		User:           user.Name,
		Fingerprint:    user.Fingerprint,
		AssetID:        assetID,
		Function:       step,
		Arguments:      args,
		ScheduledAt:    scheduled.UTC(),
		StartedAt:      started.UTC(),
		StartedSeconds: started.Sub(t0).Seconds(),
	}
	var proposal *client.Proposal
	var propErr error
	if contract != nil {
		allOpts := append([]client.ProposalOption{client.WithArguments(args...)}, opts...)
		proposal, propErr = contract.NewProposal(step, allOpts...)
		if propErr == nil {
			a.TransactionID = proposal.TransactionID()
		}
	} else {
		propErr = fmt.Errorf("missing contract for %s", step)
	}
	recordAttempt(files, a)
	requestCtx := context.WithValue(ctx, attemptContextKey{}, attemptID)
	r, result := executeProposal(requestCtx, proposal, a, started, t0, propErr)
	r.WorkflowID = workflowID
	r.WorkflowStep = step
	return r, result
}

func runWorkflowSmoke(opts pilotOptions, flow string) (map[string]any, error) {
	users, conn, err := connectPilotUsers(opts)
	if err != nil {
		return nil, err
	}
	defer conn.Close()
	defer func() {
		for _, u := range users {
			u.Gateway.Close()
		}
	}()
	if opts.App == appAuction && len(users) < 3 {
		return nil, fmt.Errorf("auction requires at least 3 user identities")
	}
	if len(users) < 2 {
		return nil, fmt.Errorf("%s requires at least 2 user identities", opts.App)
	}
	var adminUser *pilotUser
	if opts.App == appPayment || opts.App == appChannel || opts.App == appFairExchange {
		adminCert, adminKey := resolveAdminPaths(opts)
		if adminCert != "" && adminKey != "" {
			adm, admErr := connectSingleUser("Admin", "Org1MSP", adminCert, adminKey, conn, opts)
			if admErr == nil {
				defer adm.Gateway.Close()
				adminUser = &adm
			}
		}
		if err := setupExchangeApp(scaleOptions{pilotOptions: opts}, users, adminUser, nil); err != nil {
			return nil, err
		}
	} else if opts.App == appAuction {
		if err := setupAuctionApp(users, nil); err != nil {
			return nil, err
		}
	}

	t0 := time.Now()
	wfID := opts.RunID + "-smoke-wf"
	so := scaleOptions{pilotOptions: opts, FairExchangeFlow: flow}
	commits, verifyFn, wfErr := executeAppWorkflow(context.Background(), so, 0, wfID, users, t0, t0, nil)
	verified := false
	if wfErr == nil && verifyFn != nil {
		var vErr error
		verified, vErr = verifyFn()
		if vErr != nil {
			wfErr = fmt.Errorf("verify: %w", vErr)
		} else if !verified {
			wfErr = fmt.Errorf("final state verification failed")
		}
	}
	blocks := newBlockMetricsTracker()
	for _, c := range commits {
		blocks.RecordCommit(c.BlockNumber, c.ObservedAt, c.ProposalBytes, c.EndorsementBytes, c.TxBytes)
	}
	cryptoMode, _ := resolveCryptoMode(opts.CryptoMode, users[0].IsPQ)
	report := map[string]any{
		"run_id":               opts.RunID,
		"app":                  opts.App,
		"crypto_mode":          cryptoMode,
		"signature_scheme":     users[0].SchemeOrDefault(),
		"hash_algorithm":       users[0].HashAlgorithm,
		"is_pq":                users[0].IsPQ,
		"workflow_id":          wfID,
		"steps":                commits,
		"elapsed_seconds":      time.Since(t0).Seconds(),
		"final_state_verified": verified,
		"block_metrics":        blocks.Summary(),
	}
	return report, wfErr
}

func runWorkflowScale(o scaleOptions, files *pilotFiles, meter *trafficMeter, blocks *blockMetricsTracker, users []pilotUser, conn *grpc.ClientConn, cryptoMode, scheme string, manifest map[string]any) error {
	wfFile, err := os.OpenFile(filepath.Join(filepath.Dir(files.files["manifest.json"].Name()), "workflows.jsonl"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	defer wfFile.Close()

	var adminUser *pilotUser
	if o.App == appPayment || o.App == appChannel || o.App == appFairExchange {
		adminCert, adminKey := resolveAdminPaths(o.pilotOptions)
		if adminCert != "" && adminKey != "" {
			adm, admErr := connectSingleUser("Admin", "Org1MSP", adminCert, adminKey, conn, o.pilotOptions)
			if admErr == nil {
				defer adm.Gateway.Close()
				adminUser = &adm
			}
		}
		if err := setupExchangeApp(o, users, adminUser, files); err != nil {
			return err
		}
	} else if o.App == appAuction {
		if err := setupAuctionApp(users, files); err != nil {
			return err
		}
	}

	slots := o.UserCount * o.TransfersPerUser
	interval := time.Duration(float64(time.Second) / o.TPS)
	window := time.Duration(float64(time.Second) * float64(slots) / o.TPS)

	var stopObserver func()
	if o.BlockEvents && len(users) > 0 {
		stopObserver = blocks.StartObserver(context.Background(), o.pilotOptions, users[0].Material)
		defer stopObserver()
	}

	tx0, rx0 := meter.tx.Load(), meter.rx.Load()
	t0 := time.Now()
	ctx, cancel := context.WithDeadline(context.Background(), t0.Add(window+pilotDrain))
	defer cancel()
	if err := files.overwriteJSON("timing.json", map[string]any{
		"measurement_start": t0.UTC(),
		"measurement_end":   t0.Add(window).UTC(),
		"drain_deadline":    t0.Add(window + pilotDrain).UTC(),
	}); err != nil {
		return err
	}

	tracker := newWorkflowTracker(o.App, slots)
	type slotCompletion struct {
		slot    int
		wf      workflowOutcome
		commits []pilotCommit
		verify  func() (bool, error)
	}
	results := make(chan slotCompletion, o.MaxInFlight)
	active := map[int]bool{}
	completed := map[int]slotCompletion{}

	consume := func(sc slotCompletion) error {
		delete(active, sc.slot)
		for i := range sc.commits {
			b := meter.forAttempt(sc.commits[i].AttemptID)
			sc.commits[i].RPCBytes = &b
			blocks.RecordCommit(sc.commits[i].BlockNumber, sc.commits[i].ObservedAt, sc.commits[i].ProposalBytes, sc.commits[i].EndorsementBytes, sc.commits[i].TxBytes)
			if err := files.write("commits.jsonl", sc.commits[i]); err != nil {
				return err
			}
		}
		tracker.Record(sc.wf)
		if err := json.NewEncoder(wfFile).Encode(sc.wf); err != nil {
			return err
		}
		completed[sc.slot] = sc
		return nil
	}

	waitUntil := func(deadline time.Time) error {
		timer := time.NewTimer(time.Until(deadline))
		defer timer.Stop()
		for {
			select {
			case sc := <-results:
				if err := consume(sc); err != nil {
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
		for len(results) > 0 {
			if err := consume(<-results); err != nil {
				return err
			}
		}
		if len(active) >= o.MaxInFlight || time.Since(t0) >= time.Duration(slot+1)*interval {
			reason := "in_flight_limit"
			if len(active) < o.MaxInFlight {
				reason = "slot_expired"
			}
			if err := files.write("missed.jsonl", map[string]any{"slot": slot, "scheduled_at": scheduled.UTC(), "observed_at": time.Now().UTC(), "reason": reason}); err != nil {
				return err
			}
			continue
		}
		active[slot] = true
		go func(s int, sched time.Time) {
			wfID := fmt.Sprintf("%s-wf-%06d", o.RunID, s)
			wfStart := time.Now()
			commits, verifyFn, wfErr := executeAppWorkflow(ctx, o, s, wfID, users, t0, sched, files)
			wfEnd := time.Now()
			ok := wfErr == nil && len(commits) > 0 && commits[len(commits)-1].Category == "valid"
			errMsg := ""
			if wfErr != nil {
				errMsg = wfErr.Error()
			}
			results <- slotCompletion{
				slot:    s,
				commits: commits,
				verify:  verifyFn,
				wf: workflowOutcome{
					WorkflowID:     wfID,
					Slot:           s,
					App:            o.App,
					StartedAt:      wfStart.UTC(),
					FinishedAt:     wfEnd.UTC(),
					ElapsedSeconds: wfEnd.Sub(wfStart).Seconds(),
					Steps:          len(commits),
					Successful:     ok,
					Error:          errMsg,
				},
			}
		}(slot, scheduled)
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
	if stopObserver != nil {
		stopObserver()
	}

	verifiedCount := 0
	sortedSlots := make([]int, 0, len(completed))
	for s := range completed {
		sortedSlots = append(sortedSlots, s)
	}
	sort.Ints(sortedSlots)
	for _, s := range sortedSlots {
		sc := completed[s]
		match := false
		var errStr string
		if sc.wf.Successful && sc.verify != nil {
			ok, vErr := sc.verify()
			match = ok && vErr == nil
			if vErr != nil {
				errStr = vErr.Error()
			}
		}
		if match {
			verifiedCount++
			tracker.MarkVerified(sc.wf.WorkflowID, true)
		}
		if err := files.write("state.jsonl", map[string]any{
			"slot":        s,
			"workflow_id": sc.wf.WorkflowID,
			"match":       match,
			"error":       errStr,
			"checked_at":  time.Now().UTC(),
		}); err != nil {
			return err
		}
	}

	cohortSeconds := time.Since(t0).Seconds()
	blockSummary := blocks.Summary()
	wfSummary := tracker.Summary(windowObserved, cohortSeconds, t0.Add(window))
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
		"app":                        o.App,
		"crypto_mode":                cryptoMode,
		"signature_scheme":           scheme,
		"scope":                      manifest["traffic_scope"],
		"transport_definition":       manifest["transport_bytes"],
		"per_transaction_definition": manifest["per_transaction_bytes"],
		"measurement_seconds":        windowObserved,
		"measurement_sent_bytes":     txWindow,
		"measurement_received_bytes": rxWindow,
		"cohort_seconds":             cohortSeconds,
		"cohort_sent_bytes":          meter.tx.Load() - tx0,
		"cohort_received_bytes":      meter.rx.Load() - rx0,
		"block_metrics":              blockSummary,
		"workflow_metrics":           wfSummary,
	}
	if err := writeScaleJSON(filepath.Join(filepath.Dir(files.files["manifest.json"].Name()), "traffic.json"), traffic); err != nil {
		return err
	}
	if err := files.flush(); err != nil {
		return err
	}
	if wfSummary.WorkflowsCompleted != slots || verifiedCount != slots {
		return fmt.Errorf("%s run incomplete: %d/%d workflows completed, %d/%d verified", o.App, wfSummary.WorkflowsCompleted, slots, verifiedCount, slots)
	}
	return nil
}

func queryBigIntBalance(contract *client.Contract, accountID string) (int64, error) {
	raw, err := contract.EvaluateTransaction("Balance", accountID)
	if err != nil {
		return 0, err
	}
	var balStr string
	if json.Unmarshal(raw, &balStr) != nil {
		balStr = strings.Trim(strings.TrimSpace(string(raw)), "\"")
	}
	var val int64
	if _, err := fmt.Sscanf(balStr, "%d", &val); err != nil {
		return 0, fmt.Errorf("parse balance %q: %w", balStr, err)
	}
	return val, nil
}

func safePaymentRef(raw string) string {
	valid := len(raw) > 0 && len(raw) <= 64
	for i := 0; i < len(raw) && valid; i++ {
		c := raw[i]
		if !((c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9') || c == '_' || c == '-') {
			valid = false
		}
	}
	if valid {
		return raw
	}
	return sha256HexString(raw)[:32]
}

func setupExchangeApp(o scaleOptions, users []pilotUser, admin *pilotUser, files *pilotFiles) error {
	for i := range users {
		res, err := users[i].Contract.SubmitTransaction("Register")
		if err != nil {
			return fmt.Errorf("register %s: %w", users[i].Name, err)
		}
		users[i].AccountID = string(res)
		if users[i].AccountID == "" {
			acct, qErr := users[i].Contract.EvaluateTransaction("AccountID")
			if qErr != nil {
				return fmt.Errorf("account id %s: %w", users[i].Name, qErr)
			}
			users[i].AccountID = string(acct)
		}
	}
	if admin != nil {
		admRes, err := admin.Contract.SubmitTransaction("Register")
		if err != nil {
			return fmt.Errorf("register admin: %w", err)
		}
		admin.AccountID = string(admRes)
		if admin.AccountID == "" {
			if acct, qErr := admin.Contract.EvaluateTransaction("AccountID"); qErr == nil {
				admin.AccountID = string(acct)
			}
		}
		if _, err := admin.Contract.EvaluateTransaction("TotalSupply"); err != nil {
			if _, initErr := admin.Contract.SubmitTransaction("InitializeSupply", "1000000000"); initErr != nil {
				return fmt.Errorf("initialize supply: %w", initErr)
			}
		}
		adminBal, balErr := queryBigIntBalance(admin.Contract, admin.AccountID)
		if balErr == nil && adminBal > 0 {
			perUserBudget := adminBal / int64(len(users)+1)
			desired := int64(100000)
			if perUserBudget < desired {
				desired = perUserBudget
			}
			if desired > 0 {
				for i := range users {
					curBal, _ := queryBigIntBalance(users[i].Contract, users[i].AccountID)
					if curBal >= desired {
						continue
					}
					topUp := desired - curBal
					ref := safePaymentRef(fmt.Sprintf("%s-fund-%d", o.RunID, i))
					if _, err := admin.Contract.SubmitTransaction("Pay", users[i].AccountID, fmt.Sprintf("%d", topUp), ref); err != nil {
						return fmt.Errorf("fund %s: %w", users[i].Name, err)
					}
				}
			}
		}
	}
	if files != nil {
		return files.write("setup.jsonl", map[string]any{
			"app":        o.App,
			"users":      len(users),
			"registered": true,
			"funded":     admin != nil,
		})
	}
	return nil
}

func setupAuctionApp(users []pilotUser, files *pilotFiles) error {
	for i := range users {
		idBytes, err := users[i].Contract.EvaluateTransaction("GetSubmittingClientIdentity")
		if err != nil {
			return fmt.Errorf("auction client id %s: %w", users[i].Name, err)
		}
		users[i].ClientID = string(idBytes)
	}
	if files != nil {
		return files.write("setup.jsonl", map[string]any{
			"app":   appAuction,
			"users": len(users),
		})
	}
	return nil
}

func recordAttempt(files *pilotFiles, a pilotAttempt) {
	if files != nil {
		_ = files.write("attempts.jsonl", a)
	}
}

func runWorkflowStep(ctx context.Context, files *pilotFiles, commits *[]pilotCommit, runID, wfID string, slot, idx int, actor pilotUser, fn, assetID string, t0, scheduled time.Time, args []string, opts ...client.ProposalOption) ([]byte, error) {
	aid := fmt.Sprintf("%s-s%02d", wfID, idx)
	c, res := submitMeasured(ctx, files, actor.Contract, runID, aid, wfID, fn, assetID, slot, actor, t0, scheduled, args, opts...)
	*commits = append(*commits, c)
	if c.Category != "valid" {
		return res, fmt.Errorf("%s failed: %s", fn, c.Error)
	}
	return res, nil
}

func selectWorkflowPair(users []pilotUser, slot int) (pilotUser, pilotUser) {
	if len(users) >= 4 {
		pairs := len(users) / 2
		pair := slot % pairs
		return users[2*pair], users[2*pair+1]
	}
	return users[slot%len(users)], users[(slot+1)%len(users)]
}

func executeAppWorkflow(ctx context.Context, o scaleOptions, slot int, wfID string, users []pilotUser, t0, scheduled time.Time, files *pilotFiles) ([]pilotCommit, func() (bool, error), error) {
	switch o.App {
	case appPayment:
		sender, receiver := selectWorkflowPair(users, slot)
		ref := safePaymentRef(fmt.Sprintf("%s-p-%06d", o.RunID, slot))
		var commits []pilotCommit
		_, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 0, sender, "Pay", ref, t0, scheduled, []string{receiver.AccountID, "1", ref})
		verify := func() (bool, error) {
			data, err := sender.Contract.EvaluateTransaction("Receipt", sender.AccountID, ref)
			if err != nil {
				return false, err
			}
			var rcpt struct {
				Payee string `json:"payee"`
				Units string `json:"units"`
			}
			if err := json.Unmarshal(data, &rcpt); err != nil {
				return false, err
			}
			return rcpt.Payee == receiver.AccountID && rcpt.Units == "1", nil
		}
		return commits, verify, err

	case appChannel:
		payer, payee := selectWorkflowPair(users, slot)
		chain := payWordChain(wfID, 10)
		var commits []pilotCommit
		// OpenChannel(payee, deposit, timeoutSeconds, hashAnchor) -> channelID
		chRes, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 0, payer, "OpenChannel", wfID, t0, scheduled, []string{payee.AccountID, "10", "300", chain[0]})
		if err != nil {
			return commits, nil, err
		}
		channelID := string(chRes)
		// ClaimChannel(channelID, units, proof) -> Channel JSON (PayWord w_5 proves 5 units from w_0)
		if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 1, payee, "ClaimChannel", wfID, t0, scheduled, []string{channelID, "5", chain[5]}); err != nil {
			return commits, nil, err
		}
		// CooperativeClose(channelID, finalAmount, nonce, proof) -> settles up to 8 using w_8 and refunds 2
		if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 2, payee, "CooperativeClose", wfID, t0, scheduled, []string{channelID, "8", "2", chain[8]}); err != nil {
			return commits, nil, err
		}
		verify := func() (bool, error) {
			data, err := payee.Contract.EvaluateTransaction("Channel", channelID)
			if err != nil {
				return false, err
			}
			var ch struct {
				Status  string `json:"status"`
				Claimed string `json:"claimed"`
				Deposit string `json:"deposit"`
			}
			if err := json.Unmarshal(data, &ch); err != nil {
				return false, err
			}
			return ch.Status == "closed" && ch.Claimed == "8" && ch.Deposit == "10", nil
		}
		return commits, verify, nil

	case appFairExchange:
		seller, buyer := selectWorkflowPair(users, slot)
		var commits []pilotCommit
		if o.FairExchangeFlow == "dvp" {
			assetRes, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 0, seller, "CreateAsset", wfID, t0, scheduled, []string{"exchange-" + wfID})
			if err != nil {
				return commits, nil, err
			}
			assetID := string(assetRes)
			offerRes, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 1, seller, "OpenOffer", wfID, t0, scheduled, []string{assetID, buyer.AccountID, "10"})
			if err != nil {
				return commits, nil, err
			}
			offerID := string(offerRes)
			if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 2, buyer, "AcceptOffer", wfID, t0, scheduled, []string{offerID}); err != nil {
				return commits, nil, err
			}
			verify := func() (bool, error) {
				offerBytes, err := buyer.Contract.EvaluateTransaction("Offer", offerID)
				if err != nil {
					return false, err
				}
				var offer struct {
					Status string `json:"status"`
				}
				if err := json.Unmarshal(offerBytes, &offer); err != nil {
					return false, err
				}
				assetBytes, err := buyer.Contract.EvaluateTransaction("Asset", assetID)
				if err != nil {
					return false, err
				}
				var ast struct {
					Owner string `json:"owner"`
					Lock  string `json:"lock"`
				}
				if err := json.Unmarshal(assetBytes, &ast); err != nil {
					return false, err
				}
				return offer.Status == "settled" && ast.Owner == buyer.AccountID && ast.Lock == "", nil
			}
			return commits, verify, nil
		}
		// Default HTLC Atomic Swap flow: LockSwap(target, counterparty, hashlockSHA256, timeoutSeconds) -> ClaimSwap(swapID, preimage)
		preimage := "preimage-" + wfID
		hashlock := sha256HexString(preimage)
		swapRes, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 0, seller, "LockSwap", wfID, t0, scheduled, []string{"10", buyer.AccountID, hashlock, "300"})
		if err != nil {
			return commits, nil, err
		}
		swapID := string(swapRes)
		if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 1, buyer, "ClaimSwap", wfID, t0, scheduled, []string{swapID, preimage}); err != nil {
			return commits, nil, err
		}
		verify := func() (bool, error) {
			swapBytes, err := buyer.Contract.EvaluateTransaction("Swap", swapID)
			if err != nil {
				return false, err
			}
			var sw struct {
				Status   string `json:"status"`
				Preimage string `json:"preimage"`
			}
			if err := json.Unmarshal(swapBytes, &sw); err != nil {
				return false, err
			}
			return sw.Status == "claimed" && sw.Preimage == preimage, nil
		}
		return commits, verify, nil

	case appAuction:
		seller := users[slot%len(users)]
		bidder1 := users[(slot+1)%len(users)]
		bidder2 := users[(slot+2)%len(users)]
		var commits []pilotCommit
		if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, 0, seller, "CreateAuction", wfID, t0, scheduled, []string{wfID, "benchmark-item"}); err != nil {
			return commits, nil, err
		}
		type bidEntry struct {
			user  pilotUser
			bidID string
			tmap  map[string][]byte
		}
		bidders := []struct {
			user  pilotUser
			price int
		}{{bidder1, 10}, {bidder2, 20}}
		var placed []bidEntry
		stepIdx := 1
		for _, b := range bidders {
			payload, _ := json.Marshal(map[string]any{
				"objectType": "bid",
				"price":      b.price,
				"org":        b.user.MSPID,
				"bidder":     b.user.ClientID,
			})
			tmap := map[string][]byte{"bid": payload}
			bidIDBytes, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, stepIdx, b.user, "Bid", wfID, t0, scheduled, []string{wfID}, client.WithTransient(tmap), client.WithEndorsingOrganizations(b.user.MSPID))
			stepIdx++
			if err != nil {
				return commits, nil, err
			}
			bidID := string(bidIDBytes)
			if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, stepIdx, b.user, "SubmitBid", wfID, t0, scheduled, []string{wfID, bidID}); err != nil {
				return commits, nil, err
			}
			stepIdx++
			placed = append(placed, bidEntry{user: b.user, bidID: bidID, tmap: tmap})
		}
		if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, stepIdx, seller, "CloseAuction", wfID, t0, scheduled, []string{wfID}); err != nil {
			return commits, nil, err
		}
		stepIdx++
		for _, p := range placed {
			if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, stepIdx, p.user, "RevealBid", wfID, t0, scheduled, []string{wfID, p.bidID}, client.WithTransient(p.tmap)); err != nil {
				return commits, nil, err
			}
			stepIdx++
		}
		if _, err := runWorkflowStep(ctx, files, &commits, o.RunID, wfID, slot, stepIdx, seller, "EndAuction", wfID, t0, scheduled, []string{wfID}); err != nil {
			return commits, nil, err
		}
		verify := func() (bool, error) {
			data, err := seller.Contract.EvaluateTransaction("QueryAuction", wfID)
			if err != nil {
				return false, err
			}
			var auc struct {
				Status string `json:"status"`
				Price  int    `json:"price"`
				Winner string `json:"winner"`
			}
			if err := json.Unmarshal(data, &auc); err != nil {
				return false, err
			}
			return auc.Status == "ended" && auc.Price == 20 && auc.Winner == bidder2.ClientID, nil
		}
		return commits, verify, nil

	default:
		return nil, nil, fmt.Errorf("unsupported workflow app %q", o.App)
	}
}
