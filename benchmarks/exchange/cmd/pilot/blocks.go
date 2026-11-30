// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"crypto/x509"
	"math"
	"os"
	"sort"
	"sync"
	"time"

	"github.com/hyperledger/fabric-gateway/pkg/client"
	"google.golang.org/grpc"
	"google.golang.org/grpc/credentials"
	"google.golang.org/protobuf/proto"
)

type floatSummary struct {
	Count   int     `json:"count"`
	Min     float64 `json:"min,omitempty"`
	Mean    float64 `json:"mean,omitempty"`
	P50     float64 `json:"p50,omitempty"`
	P95     float64 `json:"p95,omitempty"`
	Max     float64 `json:"max,omitempty"`
	Missing bool    `json:"missing,omitempty"`
}

type intSummary struct {
	Count int     `json:"count"`
	Total int64   `json:"total"`
	Min   int64   `json:"min,omitempty"`
	Mean  float64 `json:"mean,omitempty"`
	P50   int64   `json:"p50,omitempty"`
	P95   int64   `json:"p95,omitempty"`
	Max   int64   `json:"max,omitempty"`
}

type blockDetail struct {
	BlockNumber       uint64     `json:"block_number"`
	FirstObservedAt   *time.Time `json:"first_observed_at,omitempty"`
	EventObservedAt   *time.Time `json:"event_observed_at,omitempty"`
	BlockBytes        int64      `json:"block_bytes,omitempty"`
	EventTxCount      int        `json:"event_tx_count,omitempty"`
	CommitCount       int        `json:"commit_count"`
	TotalTxBytes      int64      `json:"total_tx_bytes,omitempty"`
	TotalProposalByte int64      `json:"total_proposal_bytes,omitempty"`
}

type txSizeSummary struct {
	ProposalBytes    intSummary `json:"proposal_bytes"`
	EndorsementBytes intSummary `json:"endorsement_bytes"`
	TxBytes          intSummary `json:"tx_bytes"`
}

type blockMetricsSummary struct {
	BlockCount                  int           `json:"block_count"`
	BlockNumbers                []uint64      `json:"block_numbers"`
	BlockEventsObserved         int           `json:"block_events_observed"`
	BlockObserverError          string        `json:"block_observer_error,omitempty"`
	BlockCreationLatencySeconds floatSummary  `json:"block_creation_latency_seconds"`
	CommitBlockIntervalsSeconds floatSummary  `json:"commit_block_intervals_seconds"`
	EventBlockIntervalsSeconds  floatSummary  `json:"event_block_intervals_seconds"`
	BlockSizeBytes              intSummary    `json:"block_size_bytes"`
	TxSizeBytes                 txSizeSummary `json:"tx_size_bytes"`
	Blocks                      []blockDetail `json:"blocks,omitempty"`
}

type blockRecord struct {
	blockNumber       uint64
	commitObservedAt  time.Time
	hasCommitObserved bool
	eventObservedAt   time.Time
	hasEventObserved  bool
	blockBytes        int64
	eventTxCount      int
	commitCount       int
	totalTxBytes      int64
	totalProposalByte int64
}

type blockMetricsTracker struct {
	mu            sync.Mutex
	blocks        map[uint64]*blockRecord
	proposalSizes []int64
	endorseSizes  []int64
	txSizes       []int64
	observerErr   string
}

func newBlockMetricsTracker() *blockMetricsTracker {
	return &blockMetricsTracker{
		blocks: map[uint64]*blockRecord{},
	}
}

func (b *blockMetricsTracker) getOrCreateLocked(blockNumber uint64) *blockRecord {
	rec := b.blocks[blockNumber]
	if rec == nil {
		rec = &blockRecord{blockNumber: blockNumber}
		b.blocks[blockNumber] = rec
	}
	return rec
}

func (b *blockMetricsTracker) RecordCommit(blockNumber uint64, observedAt time.Time, proposalBytes, endorsementBytes, txBytes int64) {
	b.mu.Lock()
	defer b.mu.Unlock()
	if proposalBytes > 0 {
		b.proposalSizes = append(b.proposalSizes, proposalBytes)
	}
	if endorsementBytes > 0 {
		b.endorseSizes = append(b.endorseSizes, endorsementBytes)
	}
	if txBytes > 0 {
		b.txSizes = append(b.txSizes, txBytes)
	}
	if blockNumber == 0 {
		return
	}
	rec := b.getOrCreateLocked(blockNumber)
	utc := observedAt.UTC()
	if !rec.hasCommitObserved || utc.Before(rec.commitObservedAt) {
		rec.commitObservedAt = utc
		rec.hasCommitObserved = true
	}
	rec.commitCount++
	rec.totalTxBytes += txBytes
	rec.totalProposalByte += proposalBytes
}

func (b *blockMetricsTracker) RecordBlockEvent(blockNumber uint64, observedAt time.Time, blockBytes int64, txCount int) {
	b.mu.Lock()
	defer b.mu.Unlock()
	rec := b.getOrCreateLocked(blockNumber)
	utc := observedAt.UTC()
	if !rec.hasEventObserved || utc.Before(rec.eventObservedAt) {
		rec.eventObservedAt = utc
		rec.hasEventObserved = true
	}
	if blockBytes > rec.blockBytes {
		rec.blockBytes = blockBytes
	}
	if txCount > rec.eventTxCount {
		rec.eventTxCount = txCount
	}
}

func (b *blockMetricsTracker) setObserverError(err error) {
	if err == nil {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	b.observerErr = err.Error()
}

// StartObserver opens a dedicated un-metered Gateway connection to listen for Network.BlockEvents
// so block sizes and arrival intervals are captured without polluting application trafficMeter bytes.
func (b *blockMetricsTracker) StartObserver(parent context.Context, opts pilotOptions, mat *signingMaterial) func() {
	if mat == nil || opts.Endpoint == "" || opts.TLS == "" || opts.Channel == "" {
		return func() {}
	}
	pemBytes, err := os.ReadFile(opts.TLS)
	if err != nil {
		b.setObserverError(err)
		return func() {}
	}
	pool := x509.NewCertPool()
	if !pool.AppendCertsFromPEM(pemBytes) {
		return func() {}
	}
	conn, err := grpc.NewClient(opts.Endpoint, grpc.WithTransportCredentials(credentials.NewClientTLSFromCert(pool, opts.Peer)))
	if err != nil {
		b.setObserverError(err)
		return func() {}
	}
	gw, err := client.Connect(
		mat.Identity,
		client.WithSign(mat.Sign),
		client.WithHash(mat.Hash),
		client.WithClientConnection(conn),
	)
	if err != nil {
		conn.Close()
		b.setObserverError(err)
		return func() {}
	}
	obsCtx, cancel := context.WithCancel(parent)
	events, err := gw.GetNetwork(opts.Channel).BlockEvents(obsCtx)
	if err != nil {
		cancel()
		gw.Close()
		conn.Close()
		b.setObserverError(err)
		return func() {}
	}
	var wg sync.WaitGroup
	wg.Add(1)
	go func() {
		defer wg.Done()
		for {
			select {
			case <-obsCtx.Done():
				return
			case blk, ok := <-events:
				if !ok || blk == nil {
					return
				}
				raw, marshalErr := proto.Marshal(blk)
				var size int64
				if marshalErr == nil {
					size = int64(len(raw))
				}
				txCount := 0
				if data := blk.GetData(); data != nil {
					txCount = len(data.GetData())
				}
				var num uint64
				if hdr := blk.GetHeader(); hdr != nil {
					num = hdr.GetNumber()
				}
				b.RecordBlockEvent(num, time.Now(), size, txCount)
			}
		}
	}()
	return func() {
		cancel()
		gw.Close()
		conn.Close()
		wg.Wait()
	}
}

func summarizeFloats(values []float64) floatSummary {
	if len(values) == 0 {
		return floatSummary{Missing: true}
	}
	sorted := append([]float64(nil), values...)
	sort.Float64s(sorted)
	var sum float64
	for _, v := range sorted {
		sum += v
	}
	p50Idx := max(0, int(math.Ceil(float64(len(sorted))*0.5))-1)
	p95Idx := max(0, int(math.Ceil(float64(len(sorted))*0.95))-1)
	return floatSummary{
		Count: len(sorted),
		Min:   sorted[0],
		Mean:  sum / float64(len(sorted)),
		P50:   sorted[p50Idx],
		P95:   sorted[p95Idx],
		Max:   sorted[len(sorted)-1],
	}
}

func summarizeInts(values []int64) intSummary {
	if len(values) == 0 {
		return intSummary{}
	}
	sorted := append([]int64(nil), values...)
	sort.Slice(sorted, func(i, j int) bool { return sorted[i] < sorted[j] })
	var total int64
	for _, v := range sorted {
		total += v
	}
	p50Idx := max(0, int(math.Ceil(float64(len(sorted))*0.5))-1)
	p95Idx := max(0, int(math.Ceil(float64(len(sorted))*0.95))-1)
	return intSummary{
		Count: len(sorted),
		Total: total,
		Min:   sorted[0],
		Mean:  float64(total) / float64(len(sorted)),
		P50:   sorted[p50Idx],
		P95:   sorted[p95Idx],
		Max:   sorted[len(sorted)-1],
	}
}

func computeIntervals(points []struct {
	block uint64
	at    time.Time
}) []float64 {
	if len(points) < 2 {
		return nil
	}
	var intervals []float64
	for i := 1; i < len(points); i++ {
		deltaBlocks := points[i].block - points[i-1].block
		if deltaBlocks == 0 {
			continue
		}
		dt := points[i].at.Sub(points[i-1].at).Seconds()
		if dt < 0 {
			dt = 0
		}
		intervals = append(intervals, dt/float64(deltaBlocks))
	}
	return intervals
}

func (b *blockMetricsTracker) Summary() blockMetricsSummary {
	b.mu.Lock()
	defer b.mu.Unlock()
	nums := make([]uint64, 0, len(b.blocks))
	for n := range b.blocks {
		nums = append(nums, n)
	}
	sort.Slice(nums, func(i, j int) bool { return nums[i] < nums[j] })

	var commitPoints, eventPoints []struct {
		block uint64
		at    time.Time
	}
	var blockSizes []int64
	details := make([]blockDetail, 0, len(nums))
	eventsObserved := 0

	for _, n := range nums {
		rec := b.blocks[n]
		d := blockDetail{
			BlockNumber:       n,
			BlockBytes:        rec.blockBytes,
			EventTxCount:      rec.eventTxCount,
			CommitCount:       rec.commitCount,
			TotalTxBytes:      rec.totalTxBytes,
			TotalProposalByte: rec.totalProposalByte,
		}
		if rec.hasCommitObserved {
			t := rec.commitObservedAt
			d.FirstObservedAt = &t
			commitPoints = append(commitPoints, struct {
				block uint64
				at    time.Time
			}{block: n, at: t})
		}
		if rec.hasEventObserved {
			t := rec.eventObservedAt
			d.EventObservedAt = &t
			eventsObserved++
			if rec.blockBytes > 0 {
				blockSizes = append(blockSizes, rec.blockBytes)
			}
			eventPoints = append(eventPoints, struct {
				block uint64
				at    time.Time
			}{block: n, at: t})
		}
		details = append(details, d)
	}

	commitIntervals := summarizeFloats(computeIntervals(commitPoints))
	eventIntervals := summarizeFloats(computeIntervals(eventPoints))
	primary := commitIntervals
	if eventIntervals.Count > 0 {
		primary = eventIntervals
	}

	return blockMetricsSummary{
		BlockCount:                  len(nums),
		BlockNumbers:                nums,
		BlockEventsObserved:         eventsObserved,
		BlockObserverError:          b.observerErr,
		BlockCreationLatencySeconds: primary,
		CommitBlockIntervalsSeconds: commitIntervals,
		EventBlockIntervalsSeconds:  eventIntervals,
		BlockSizeBytes:              summarizeInts(blockSizes),
		TxSizeBytes: txSizeSummary{
			ProposalBytes:    summarizeInts(b.proposalSizes),
			EndorsementBytes: summarizeInts(b.endorseSizes),
			TxBytes:          summarizeInts(b.txSizes),
		},
		Blocks: details,
	}
}
