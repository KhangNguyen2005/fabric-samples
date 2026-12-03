// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"sort"
	"strings"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
)

type twoPartyOptions struct {
	pilotOptions
	Rounds           int    `json:"rounds"`
	OutputDir        string `json:"output_directory,omitempty"`
	NetworkProfile   string `json:"network_profile,omitempty"`
	FairExchangeFlow string `json:"fair_exchange_flow,omitempty"`
}

type twoPartyStepRecord struct {
	Phase            string  `json:"phase"`
	Workflow         string  `json:"workflow"`
	Round            int     `json:"round"`
	Actor            string  `json:"actor"`
	Chaincode        string  `json:"chaincode"`
	Function         string  `json:"function"`
	Kind             string  `json:"kind"` // setup, tx, query
	TransactionID    string  `json:"transaction_id,omitempty"`
	ValidationCode   string  `json:"validation_code,omitempty"`
	BlockNumber      uint64  `json:"block_number,omitempty"`
	EndorseSeconds   float64 `json:"endorse_seconds,omitempty"`
	SubmitSeconds    float64 `json:"submit_seconds,omitempty"`
	CommitSeconds    float64 `json:"commit_seconds,omitempty"`
	TotalSeconds     float64 `json:"total_seconds"`
	ProposalBytes    int64   `json:"proposal_bytes,omitempty"`
	EndorsementBytes int64   `json:"endorsement_bytes,omitempty"`
	TxBytes          int64   `json:"tx_bytes,omitempty"`
	GRPCRequestBytes int64   `json:"grpc_request_bytes,omitempty"`
	GRPCRespBytes    int64   `json:"grpc_response_bytes,omitempty"`
	Successful       bool    `json:"successful"`
	Error            string  `json:"error,omitempty"`
}

type twoPartyWorkflowRecord struct {
	Workflow      string  `json:"workflow"`
	Round         int     `json:"round"`
	TotalSeconds  float64 `json:"total_seconds"`
	SetupSeconds  float64 `json:"setup_seconds"`
	TxSeconds     float64 `json:"tx_seconds"`
	VerifySeconds float64 `json:"verify_seconds"`
	TxCount       int     `json:"tx_count"`
	ValidTxCount  int     `json:"valid_tx_count"`
	Verified      bool    `json:"verified"`
	Error         string  `json:"error,omitempty"`
}

type twoPartyAggregate struct {
	Name             string       `json:"name"`
	Count            int          `json:"count"`
	ValidCount       int          `json:"valid_count"`
	Total            floatSummary `json:"total_seconds"`
	Endorse          floatSummary `json:"endorse_seconds,omitempty"`
	Submit           floatSummary `json:"submit_seconds,omitempty"`
	Commit           floatSummary `json:"commit_seconds,omitempty"`
	MeanTxBytes      float64      `json:"mean_tx_bytes,omitempty"`
	MeanProposalB    float64      `json:"mean_proposal_bytes,omitempty"`
	MeanEndorsementB float64      `json:"mean_endorsement_bytes,omitempty"`
}

func resolveTwoPartyWorkflows(app, flow string) ([]string, error) {
	norm := strings.ToLower(strings.TrimSpace(app))
	if norm == "" || norm == "all" {
		return []string{"asset-transfer", "payment", "channel", "fair-exchange-htlc", "fair-exchange-dvp"}, nil
	}
	switch norm {
	case appAssetTransfer, appPayment, appChannel:
		return []string{norm}, nil
	case appFairExchange:
		if flow == "dvp" {
			return []string{"fair-exchange-dvp"}, nil
		}
		if flow == "both" {
			return []string{"fair-exchange-htlc", "fair-exchange-dvp"}, nil
		}
		return []string{"fair-exchange-htlc"}, nil
	case "fair-exchange-htlc", "fair-exchange-dvp":
		return []string{norm}, nil
	default:
		return nil, fmt.Errorf("unsupported two-party -app %q (use all, asset-transfer, payment, channel, fair-exchange)", app)
	}
}

func (o twoPartyOptions) validate() error {
	if o.Rounds < 1 || o.Rounds > 1000 {
		return fmt.Errorf("rounds must be 1..1000")
	}
	_, err := resolveTwoPartyWorkflows(o.App, o.FairExchangeFlow)
	return err
}

// twoPartyMinBalance returns the minimum liquid token balance each party needs before starting rounds.
func twoPartyMinBalance(workflows []string, rounds int) int64 {
	if len(workflows) >= 4 {
		// Combined `-app all` rounds are net-zero (1+8+10 out, 19 back via DvP), needing headroom for one round's transient locks.
		return 50
	}
	need := int64(rounds)*20 + 20
	if need < 50 {
		return 50
	}
	return need
}

// twoPartyRebalancePlan returns a single peer transfer when one party is under minRequired and the other holds excess balance.
func twoPartyRebalancePlan(bal0, bal1, minRequired int64) (fromIdx, toIdx int, amount int64, ok bool) {
	if bal0 >= minRequired && bal1 >= minRequired {
		return 0, 0, 0, false
	}
	if bal0 < minRequired && bal1 > bal0 {
		xfer := (bal1 - bal0) / 2
		if xfer > 0 && bal1-xfer >= minRequired {
			return 1, 0, xfer, true
		}
	}
	if bal1 < minRequired && bal0 > bal1 {
		xfer := (bal0 - bal1) / 2
		if xfer > 0 && bal0-xfer >= minRequired {
			return 0, 1, xfer, true
		}
	}
	return 0, 0, 0, false
}

func runTwoParty(o twoPartyOptions) error {
	if err := o.validate(); err != nil {
		return err
	}
	workflows, err := resolveTwoPartyWorkflows(o.App, o.FairExchangeFlow)
	if err != nil {
		return err
	}

	dir := filepath.Join("results", o.RunID)
	if o.OutputDir != "" {
		dir = o.OutputDir
	}
	if err := os.MkdirAll(dir, 0755); err != nil {
		return err
	}
	stepsFile, err := os.OpenFile(filepath.Join(dir, "steps.jsonl"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	defer stepsFile.Close()
	wfFile, err := os.OpenFile(filepath.Join(dir, "workflows.jsonl"), os.O_CREATE|os.O_EXCL|os.O_WRONLY, 0644)
	if err != nil {
		return err
	}
	defer wfFile.Close()

	meter := &trafficMeter{}
	o.Metrics = meter
	o.UserCount = 2

	expStart := time.Now()
	steps := []twoPartyStepRecord{}
	wfRecords := []twoPartyWorkflowRecord{}
	recordStep := func(s twoPartyStepRecord) {
		steps = append(steps, s)
		_ = json.NewEncoder(stepsFile).Encode(s)
	}

	// Setup Phase 1: Connect 2 party identities + Admin.
	connectStart := time.Now()
	optsConnect := o.pilotOptions
	optsConnect.Chaincode = "basic"
	users, conn, err := connectPilotUsers(optsConnect)
	if err != nil {
		return err
	}
	defer conn.Close()
	defer func() {
		for _, u := range users {
			u.Gateway.Close()
		}
	}()
	connectDur := time.Since(connectStart).Seconds()
	recordStep(twoPartyStepRecord{
		Phase: "setup", Workflow: "setup", Round: 0, Actor: "User1,User2",
		Chaincode: "-", Function: "ConnectGateways", Kind: "setup",
		TotalSeconds: connectDur, Successful: true,
	})

	blocks := newBlockMetricsTracker()
	needBasic := false
	needExchange := false
	for _, wf := range workflows {
		if wf == "asset-transfer" {
			needBasic = true
		} else {
			needExchange = true
		}
	}

	basicContract := func(u pilotUser) *client.Contract {
		cc := "basic"
		if !needExchange && o.Chaincode != "" {
			cc = o.Chaincode
		}
		return u.Gateway.GetNetwork(o.Channel).GetContract(cc)
	}
	exchangeContract := func(u pilotUser) *client.Contract {
		cc := "paymentexchange"
		if !needBasic && o.Chaincode != "" {
			cc = o.Chaincode
		}
		return u.Gateway.GetNetwork(o.Channel).GetContract(cc)
	}

	var stopObserver func()
	if o.BlockEvents && len(users) > 0 {
		stopObserver = blocks.StartObserver(context.Background(), o.pilotOptions, users[0].Material)
		defer stopObserver()
	}

	submitStep := func(phase, wf string, round int, actor pilotUser, ccName string, contract *client.Contract, kind, fn string, args []string) (twoPartyStepRecord, []byte, error) {
		aid := fmt.Sprintf("%s-%s-r%02d-%s-%d", o.RunID, wf, round, fn, len(steps))
		started := time.Now()
		a := pilotAttempt{
			RunID: o.RunID, Slot: round, AttemptID: aid, WorkflowID: fmt.Sprintf("%s-r%02d", wf, round),
			WorkflowStep: fn, User: actor.Name, Fingerprint: actor.Fingerprint, Function: fn, Arguments: args,
			ScheduledAt: started.UTC(), StartedAt: started.UTC(), StartedSeconds: started.Sub(expStart).Seconds(),
		}
		proposal, propErr := contract.NewProposal(fn, client.WithArguments(args...))
		if propErr == nil {
			a.TransactionID = proposal.TransactionID()
		}
		reqCtx := context.WithValue(context.Background(), attemptContextKey{}, aid)
		c, res := executeProposal(reqCtx, proposal, a, started, expStart, propErr)
		b := meter.forAttempt(aid)
		blocks.RecordCommit(c.BlockNumber, c.ObservedAt, c.ProposalBytes, c.EndorsementBytes, c.TxBytes)
		rec := twoPartyStepRecord{
			Phase: phase, Workflow: wf, Round: round, Actor: actor.Name, Chaincode: ccName,
			Function: fn, Kind: kind, TransactionID: c.TransactionID, ValidationCode: c.ValidationCode,
			BlockNumber: c.BlockNumber, EndorseSeconds: c.EndorseSeconds, SubmitSeconds: c.SubmitSeconds,
			CommitSeconds: c.CommitSeconds, TotalSeconds: c.ElapsedSeconds, ProposalBytes: c.ProposalBytes,
			EndorsementBytes: c.EndorsementBytes, TxBytes: c.TxBytes,
			GRPCRequestBytes: b.Sent, GRPCRespBytes: b.Received,
			Successful: c.Category == "valid", Error: c.Error,
		}
		recordStep(rec)
		if !rec.Successful {
			return rec, res, fmt.Errorf("%s %s failed (%s): %s", wf, fn, c.ValidationCode, c.Error)
		}
		return rec, res, nil
	}

	queryStep := func(phase, wf string, round int, actor pilotUser, ccName string, contract *client.Contract, fn string, args ...string) (twoPartyStepRecord, []byte, error) {
		started := time.Now()
		data, qErr := contract.EvaluateTransaction(fn, args...)
		dur := time.Since(started).Seconds()
		rec := twoPartyStepRecord{
			Phase: phase, Workflow: wf, Round: round, Actor: actor.Name, Chaincode: ccName,
			Function: fn, Kind: "query", TotalSeconds: dur, Successful: qErr == nil,
		}
		if qErr != nil {
			rec.Error = qErr.Error()
		}
		recordStep(rec)
		return rec, data, qErr
	}

	// Setup Phase 2: Register and fund the 2 parties on paymentexchange if any exchange workflow is selected.
	exchangeSetupStart := time.Now()
	if needExchange {
		for i := range users {
			exCC := exchangeContract(users[i])
			_, res, sErr := submitStep("setup", "setup", 0, users[i], "paymentexchange", exCC, "setup", "Register", nil)
			if sErr != nil {
				return sErr
			}
			users[i].AccountID = string(res)
			if users[i].AccountID == "" {
				_, acct, qErr := queryStep("setup", "setup", 0, users[i], "paymentexchange", exCC, "AccountID")
				if qErr != nil {
					return qErr
				}
				users[i].AccountID = string(acct)
			}
		}
		adminCert, adminKey := resolveAdminPaths(o.pilotOptions)
		if adminCert != "" && adminKey != "" {
			admOpts := o.pilotOptions
			admOpts.Chaincode = "paymentexchange"
			adm, admErr := connectSingleUser("Admin", "Org1MSP", adminCert, adminKey, conn, admOpts)
			if admErr == nil {
				defer adm.Gateway.Close()
				admCC := exchangeContract(adm)
				_, admRes, sErr := submitStep("setup", "setup", 0, adm, "paymentexchange", admCC, "setup", "Register", nil)
				if sErr != nil {
					return sErr
				}
				adm.AccountID = string(admRes)
				if _, _, qErr := queryStep("setup", "setup", 0, adm, "paymentexchange", admCC, "TotalSupply"); qErr != nil {
					if _, _, initErr := submitStep("setup", "setup", 0, adm, "paymentexchange", admCC, "setup", "InitializeSupply", []string{"1000000000"}); initErr != nil {
						return initErr
					}
				}
				admBal, balErr := queryBigIntBalance(admCC, adm.AccountID)
				if balErr == nil && admBal > 0 {
					desired := int64(100000)
					if admBal/3 < desired {
						desired = admBal / 3
					}
					if desired > 0 {
						for i := range users {
							curBal, _ := queryBigIntBalance(exchangeContract(users[i]), users[i].AccountID)
							if curBal < desired {
								ref := safePaymentRef(fmt.Sprintf("%s-2p-fund-%d", o.RunID, i))
								if _, _, fErr := submitStep("setup", "setup", 0, adm, "paymentexchange", admCC, "setup", "Pay", []string{users[i].AccountID, fmt.Sprintf("%d", desired-curBal), ref}); fErr != nil {
									return fErr
								}
							}
						}
					}
				}
			}
		}
		minPartyBal := twoPartyMinBalance(workflows, o.Rounds)
		b0, err0 := queryBigIntBalance(exchangeContract(users[0]), users[0].AccountID)
		b1, err1 := queryBigIntBalance(exchangeContract(users[1]), users[1].AccountID)
		if err0 == nil && err1 == nil {
			if fromIdx, toIdx, xfer, need := twoPartyRebalancePlan(b0, b1, minPartyBal); need {
				ref := safePaymentRef(fmt.Sprintf("%s-2p-rebal", o.RunID))
				if _, _, rErr := submitStep("setup", "setup", 0, users[fromIdx], "paymentexchange", exchangeContract(users[fromIdx]), "setup", "Pay", []string{users[toIdx].AccountID, fmt.Sprintf("%d", xfer), ref}); rErr != nil {
					return rErr
				}
			}
		}
	}
	exchangeSetupDur := time.Since(exchangeSetupStart).Seconds()
	totalSetupDur := connectDur + exchangeSetupDur

	// Measurement phase: run each workflow sequentially for O.Rounds iterations between User1 and User2.
	tx0, rx0 := meter.tx.Load(), meter.rx.Load()
	measStart := time.Now()
	u1, u2 := users[0], users[1]

	for _, wf := range workflows {
		for round := 1; round <= o.Rounds; round++ {
			wfStart := time.Now()
			wfTag := fmt.Sprintf("%s-%s-r%02d", o.RunID, wf, round)
			var setupSec, txSec, verifySec float64
			var txCount, validCount int
			verified := false
			var wfErr error

			switch wf {
			case "asset-transfer":
				cc1 := basicContract(u1)
				assetID := wfTag + "-asset"
				s1, _, err := submitStep("workload", wf, round, u1, "basic", cc1, "setup", "CreateAsset", []string{assetID, "blue", "5", u1.Name, "100"})
				setupSec += s1.TotalSeconds
				if err != nil {
					wfErr = err
					break
				}
				s2, _, err := submitStep("workload", wf, round, u1, "basic", cc1, "tx", "TransferAsset", []string{assetID, u2.Name})
				txCount++
				txSec += s2.TotalSeconds
				if s2.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				q1, data, err := queryStep("workload", wf, round, u1, "basic", cc1, "ReadAsset", assetID)
				verifySec += q1.TotalSeconds
				if err == nil {
					var a asset
					if json.Unmarshal(data, &a) == nil && a.ID == assetID && a.Owner == u2.Name {
						verified = true
					} else {
						wfErr = fmt.Errorf("asset state mismatch")
					}
				} else {
					wfErr = err
				}

			case "payment":
				cc1 := exchangeContract(u1)
				ref := safePaymentRef(wfTag + "-pay")
				s1, _, err := submitStep("workload", wf, round, u1, "paymentexchange", cc1, "tx", "Pay", []string{u2.AccountID, "1", ref})
				txCount++
				txSec += s1.TotalSeconds
				if s1.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				q1, data, err := queryStep("workload", wf, round, u1, "paymentexchange", cc1, "Receipt", u1.AccountID, ref)
				verifySec += q1.TotalSeconds
				if err == nil {
					var rcpt struct {
						Payee string `json:"payee"`
						Units string `json:"units"`
					}
					if json.Unmarshal(data, &rcpt) == nil && rcpt.Payee == u2.AccountID && rcpt.Units == "1" {
						verified = true
					} else {
						wfErr = fmt.Errorf("receipt mismatch")
					}
				} else {
					wfErr = err
				}

			case "channel":
				cc1, cc2 := exchangeContract(u1), exchangeContract(u2)
				chain := payWordChain(wfTag, 10)
				s1, chBytes, err := submitStep("workload", wf, round, u1, "paymentexchange", cc1, "tx", "OpenChannel", []string{u2.AccountID, "10", "300", chain[0]})
				txCount++
				txSec += s1.TotalSeconds
				if s1.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				chID := string(chBytes)
				s2, _, err := submitStep("workload", wf, round, u2, "paymentexchange", cc2, "tx", "ClaimChannel", []string{chID, "5", chain[5]})
				txCount++
				txSec += s2.TotalSeconds
				if s2.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				s3, _, err := submitStep("workload", wf, round, u2, "paymentexchange", cc2, "tx", "CooperativeClose", []string{chID, "8", "2", chain[8]})
				txCount++
				txSec += s3.TotalSeconds
				if s3.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				q1, data, err := queryStep("workload", wf, round, u2, "paymentexchange", cc2, "Channel", chID)
				verifySec += q1.TotalSeconds
				if err == nil {
					var ch struct {
						Status  string `json:"status"`
						Claimed string `json:"claimed"`
					}
					if json.Unmarshal(data, &ch) == nil && ch.Status == "closed" && ch.Claimed == "8" {
						verified = true
					} else {
						wfErr = fmt.Errorf("channel state mismatch")
					}
				} else {
					wfErr = err
				}

			case "fair-exchange-htlc":
				cc1, cc2 := exchangeContract(u1), exchangeContract(u2)
				preimage := "preimage-" + wfTag
				hashlock := sha256HexString(preimage)
				s1, swBytes, err := submitStep("workload", wf, round, u1, "paymentexchange", cc1, "tx", "LockSwap", []string{"10", u2.AccountID, hashlock, "300"})
				txCount++
				txSec += s1.TotalSeconds
				if s1.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				swapID := string(swBytes)
				s2, _, err := submitStep("workload", wf, round, u2, "paymentexchange", cc2, "tx", "ClaimSwap", []string{swapID, preimage})
				txCount++
				txSec += s2.TotalSeconds
				if s2.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				q1, data, err := queryStep("workload", wf, round, u2, "paymentexchange", cc2, "Swap", swapID)
				verifySec += q1.TotalSeconds
				if err == nil {
					var sw struct {
						Status   string `json:"status"`
						Preimage string `json:"preimage"`
					}
					if json.Unmarshal(data, &sw) == nil && sw.Status == "claimed" && sw.Preimage == preimage {
						verified = true
					} else {
						wfErr = fmt.Errorf("swap state mismatch")
					}
				} else {
					wfErr = err
				}

			case "fair-exchange-dvp":
				cc1, cc2 := exchangeContract(u1), exchangeContract(u2)
				s0, assetBytes, err := submitStep("workload", wf, round, u1, "paymentexchange", cc1, "setup", "CreateAsset", []string{"dvp-" + wfTag})
				setupSec += s0.TotalSeconds
				if err != nil {
					wfErr = err
					break
				}
				assetID := string(assetBytes)
				// Price 19 balances payment (1) + channel net (8) + htlc (10) so each `-app all` round is net-zero between peers.
				s1, offerBytes, err := submitStep("workload", wf, round, u1, "paymentexchange", cc1, "tx", "OpenOffer", []string{assetID, u2.AccountID, "19"})
				txCount++
				txSec += s1.TotalSeconds
				if s1.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				offerID := string(offerBytes)
				s2, _, err := submitStep("workload", wf, round, u2, "paymentexchange", cc2, "tx", "AcceptOffer", []string{offerID})
				txCount++
				txSec += s2.TotalSeconds
				if s2.Successful {
					validCount++
				}
				if err != nil {
					wfErr = err
					break
				}
				q1, offerData, err := queryStep("workload", wf, round, u2, "paymentexchange", cc2, "Offer", offerID)
				q2, assetData, err2 := queryStep("workload", wf, round, u2, "paymentexchange", cc2, "Asset", assetID)
				verifySec += q1.TotalSeconds + q2.TotalSeconds
				if err == nil && err2 == nil {
					var ofr struct {
						Status string `json:"status"`
					}
					var ast struct {
						Owner string `json:"owner"`
						Lock  string `json:"lock"`
					}
					if json.Unmarshal(offerData, &ofr) == nil && json.Unmarshal(assetData, &ast) == nil &&
						ofr.Status == "settled" && ast.Owner == u2.AccountID && ast.Lock == "" {
						verified = true
					} else {
						wfErr = fmt.Errorf("dvp state mismatch")
					}
				} else if err != nil {
					wfErr = err
				} else {
					wfErr = err2
				}
			}

			wrec := twoPartyWorkflowRecord{
				Workflow:      wf,
				Round:         round,
				TotalSeconds:  time.Since(wfStart).Seconds(),
				SetupSeconds:  setupSec,
				TxSeconds:     txSec,
				VerifySeconds: verifySec,
				TxCount:       txCount,
				ValidTxCount:  validCount,
				Verified:      verified,
			}
			if wfErr != nil {
				wrec.Error = wfErr.Error()
			}
			wfRecords = append(wfRecords, wrec)
			_ = json.NewEncoder(wfFile).Encode(wrec)
			if wfErr != nil {
				return wfErr
			}
		}
	}

	measDur := time.Since(measStart).Seconds()
	txBytesTotal := meter.tx.Load() - tx0
	rxBytesTotal := meter.rx.Load() - rx0
	totalWall := time.Since(expStart).Seconds()

	cryptoMode, scheme := summarizeIdentityCrypto(users, o.CryptoMode)
	funcStats, wfStats := summarizeTwoParty(steps, wfRecords)
	blockSummary := blocks.Summary()

	summary := map[string]any{
		"run_id":                    o.RunID,
		"mode":                      "two-party",
		"parties":                   2,
		"rounds_per_workflow":       o.Rounds,
		"crypto_mode":               cryptoMode,
		"signature_scheme":          scheme,
		"network_profile":           o.NetworkProfile,
		"setup_connect_seconds":     connectDur,
		"setup_exchange_seconds":    exchangeSetupDur,
		"setup_total_seconds":       totalSetupDur,
		"workload_wall_seconds":     measDur,
		"total_experiment_seconds":  totalWall,
		"measurement_sent_bytes":    txBytesTotal,
		"measurement_received_bytes": rxBytesTotal,
		"client_gateway_mbps":       float64(txBytesTotal+rxBytesTotal) * 8.0 / 1e6 / measDur,
		"block_metrics":             blockSummary,
		"function_timings":          funcStats,
		"workflow_timings":          wfStats,
	}

	if err := writeScaleJSON(filepath.Join(dir, "two-party-summary.json"), summary); err != nil {
		return err
	}
	md := renderTwoPartyMarkdown(o, summary, funcStats, wfStats)
	if err := os.WriteFile(filepath.Join(dir, "two-party-summary.md"), []byte(md), 0644); err != nil {
		return err
	}
	fmt.Print(md)
	fmt.Printf("\nEvidence: %s\n", dir)
	return nil
}

func summarizeTwoParty(steps []twoPartyStepRecord, wfs []twoPartyWorkflowRecord) ([]twoPartyAggregate, []twoPartyAggregate) {
	byFunc := map[string][]twoPartyStepRecord{}
	for _, s := range steps {
		if s.Phase == "setup" && s.Function == "ConnectGateways" {
			continue
		}
		key := s.Chaincode + ":" + s.Function + " (" + s.Kind + ")"
		byFunc[key] = append(byFunc[key], s)
	}
	funcKeys := make([]string, 0, len(byFunc))
	for k := range byFunc {
		funcKeys = append(funcKeys, k)
	}
	sort.Strings(funcKeys)
	funcStats := make([]twoPartyAggregate, 0, len(funcKeys))
	for _, k := range funcKeys {
		list := byFunc[k]
		var totals, endorses, submits, commits []float64
		var txSum, propSum, endSum int64
		valid := 0
		for _, item := range list {
			if item.Successful {
				valid++
			}
			totals = append(totals, item.TotalSeconds)
			if item.Kind != "query" {
				endorses = append(endorses, item.EndorseSeconds)
				submits = append(submits, item.SubmitSeconds)
				commits = append(commits, item.CommitSeconds)
			}
			txSum += item.TxBytes
			propSum += item.ProposalBytes
			endSum += item.EndorsementBytes
		}
		n := float64(len(list))
		funcStats = append(funcStats, twoPartyAggregate{
			Name:             k,
			Count:            len(list),
			ValidCount:       valid,
			Total:            summarizeFloats(totals),
			Endorse:          summarizeFloats(endorses),
			Submit:           summarizeFloats(submits),
			Commit:           summarizeFloats(commits),
			MeanTxBytes:      float64(txSum) / n,
			MeanProposalB:    float64(propSum) / n,
			MeanEndorsementB: float64(endSum) / n,
		})
	}

	byWF := map[string][]twoPartyWorkflowRecord{}
	for _, w := range wfs {
		byWF[w.Workflow] = append(byWF[w.Workflow], w)
	}
	wfKeys := make([]string, 0, len(byWF))
	for k := range byWF {
		wfKeys = append(wfKeys, k)
	}
	sort.Strings(wfKeys)
	wfStats := make([]twoPartyAggregate, 0, len(wfKeys))
	for _, k := range wfKeys {
		list := byWF[k]
		var totals []float64
		valid := 0
		for _, item := range list {
			if item.Verified {
				valid++
			}
			totals = append(totals, item.TotalSeconds)
		}
		wfStats = append(wfStats, twoPartyAggregate{
			Name:       k,
			Count:      len(list),
			ValidCount: valid,
			Total:      summarizeFloats(totals),
		})
	}
	return funcStats, wfStats
}

func renderTwoPartyMarkdown(o twoPartyOptions, summary map[string]any, funcs []twoPartyAggregate, wfs []twoPartyAggregate) string {
	var sb strings.Builder
	sb.WriteString(fmt.Sprintf("# 2-Party Sequential Timing (%s, %s, profile=%s, rounds=%d)\n\n",
		summary["crypto_mode"], summary["signature_scheme"], o.NetworkProfile, o.Rounds))
	sb.WriteString("## 1. Setup & Total Experiment Time\n\n")
	sb.WriteString(fmt.Sprintf("- **Connect 2 party Gateways + Admin:** `%.3fs`\n", summary["setup_connect_seconds"]))
	sb.WriteString(fmt.Sprintf("- **PaymentExchange Register + Fund Setup:** `%.3fs`\n", summary["setup_exchange_seconds"]))
	sb.WriteString(fmt.Sprintf("- **Total Setup Time:** `%.3fs`\n", summary["setup_total_seconds"]))
	sb.WriteString(fmt.Sprintf("- **All Smart Contract Workflows Wall Time:** `%.3fs`\n", summary["workload_wall_seconds"]))
	sb.WriteString(fmt.Sprintf("- **Total End-to-End Experiment Time:** `%.3fs`\n", summary["total_experiment_seconds"]))
	sb.WriteString(fmt.Sprintf("- **Client<->Gateway Bandwidth:** `%.4f Mb/s`\n\n", summary["client_gateway_mbps"]))

	sb.WriteString("## 2. End-to-End Workflow Timing (2 Parties)\n\n")
	sb.WriteString("| Workflow | Rounds Verified | Mean (s) | Min (s) | p50 (s) | p95 (s) | Max (s) |\n")
	sb.WriteString("|---|---:|---:|---:|---:|---:|---:|\n")
	for _, w := range wfs {
		sb.WriteString(fmt.Sprintf("| %s | %d/%d | %.3f | %.3f | %.3f | %.3f | %.3f |\n",
			w.Name, w.ValidCount, w.Count, w.Total.Mean, w.Total.Min, w.Total.P50, w.Total.P95, w.Total.Max))
	}

	sb.WriteString("\n## 3. Per-Smart-Contract Step Timing & Sizes\n\n")
	sb.WriteString("| Contract : Function | Valid | Mean Total (s) | Mean Endorse (s) | Mean Submit (s) | Mean CommitWait (s) | Mean Tx Bytes |\n")
	sb.WriteString("|---|---:|---:|---:|---:|---:|---:|\n")
	for _, f := range funcs {
		sb.WriteString(fmt.Sprintf("| %s | %d/%d | %.4f | %.4f | %.4f | %.4f | %.0f |\n",
			f.Name, f.ValidCount, f.Count, f.Total.Mean, f.Endorse.Mean, f.Submit.Mean, f.Commit.Mean, f.MeanTxBytes))
	}
	return sb.String()
}
