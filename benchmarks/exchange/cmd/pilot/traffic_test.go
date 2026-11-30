// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"io"
	"math"
	"net"
	"os"
	"path/filepath"
	"sync"
	"testing"
	"time"

	"google.golang.org/grpc/stats"
)

func TestConcurrentRPCBytesStayWithTheirAttempt(t *testing.T) {
	m := &trafficMeter{}
	var wg sync.WaitGroup
	for _, id := range []string{"one", "two"} {
		wg.Add(1)
		go func() {
			defer wg.Done()
			ctx := context.WithValue(context.Background(), attemptContextKey{}, id)
			for i := 0; i < 100; i++ {
				m.HandleRPC(ctx, &stats.OutPayload{WireLength: 15})
				m.HandleRPC(ctx, &stats.InPayload{WireLength: 25})
			}
		}()
	}
	wg.Wait()
	m.HandleRPC(context.Background(), &stats.OutPayload{WireLength: 999}) // Unmeasured setup.
	for _, id := range []string{"one", "two"} {
		if got := m.forAttempt(id); got.Sent != 1500 || got.Received != 2500 {
			t.Fatalf("%s: %+v", id, got)
		}
	}
}

func TestTransportCountersUseActualReadAndWriteLengths(t *testing.T) {
	a, b := net.Pipe()
	defer a.Close()
	defer b.Close()
	m := &trafficMeter{}
	c := &trafficConn{Conn: a, meter: m}
	done := make(chan error, 1)
	go func() { _, err := b.Write([]byte("hello")); done <- err }()
	buffer := make([]byte, 5)
	if _, err := io.ReadFull(c, buffer); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	go func() { _, err := io.ReadFull(b, make([]byte, 3)); done <- err }()
	if _, err := c.Write([]byte("bye")); err != nil {
		t.Fatal(err)
	}
	if err := <-done; err != nil {
		t.Fatal(err)
	}
	if m.tx.Load() != 3 || m.rx.Load() != 5 {
		t.Fatal("incorrect transport totals")
	}
}

func TestScaleAssetRotationAndValidation(t *testing.T) {
	for _, count := range []int{5, 20, 100} {
		seen := map[string]bool{}
		for slot := 0; slot < count*5; slot++ {
			a := scaleAsset("test", slot, count, false)
			if seen[a.ID] {
				t.Fatal("duplicate asset")
			}
			seen[a.ID] = true
		}
		if scaleAsset("test", count-1, count, true).Owner != "User1" {
			t.Fatal("owner rotation failed")
		}
	}
	valid := scaleOptions{pilotOptions: pilotOptions{UserCount: 100}, TransfersPerUser: 5, TPS: 5, MaxInFlight: 64}
	if err := valid.validate(); err != nil {
		t.Fatal(err)
	}
	for _, rate := range []float64{0, -1, math.NaN(), math.Inf(1)} {
		bad := valid
		bad.TPS = rate
		if bad.validate() == nil {
			t.Fatal("invalid TPS accepted")
		}
	}
}

func TestCapacityEvidenceFlushAndUncappedLoad(t *testing.T) {
	dir := t.TempDir()
	files, err := openPilotFiles(dir)
	if err != nil {
		t.Fatal(err)
	}
	defer files.close()
	files.buffer()
	if err := files.write("attempts.jsonl", map[string]int{"slot": 1}); err != nil {
		t.Fatal(err)
	}
	if err := files.flush(); err != nil {
		t.Fatal(err)
	}
	data, err := os.ReadFile(filepath.Join(dir, "attempts.jsonl"))
	if err != nil || string(data) != "{\"slot\":1}\n" {
		t.Fatalf("buffered evidence not persisted: %q, %v", data, err)
	}
	opts := scaleOptions{pilotOptions: pilotOptions{UserCount: 100}, TransfersPerUser: 3840,
		TPS: 2560, MaxInFlight: 2048, SetupConcurrency: 32, BufferedEvidence: true}
	if err := opts.validate(); err != nil {
		t.Fatal(err)
	}
	opts.TransfersPerUser, opts.TPS = 30000, 20000
	opts.MaxInFlight = 16384
	if err := opts.validate(); err != nil {
		t.Fatalf("artificial TPS or asset ceiling remains: %v", err)
	}
	opts.TransfersPerUser = int(^uint(0) >> 1)
	if opts.validate() == nil {
		t.Fatal("integer overflow accepted")
	}
	opts.TransfersPerUser, opts.TPS = 1, float64(time.Second)+1
	if opts.validate() == nil {
		t.Fatal("unrepresentable scheduler interval accepted")
	}
}
