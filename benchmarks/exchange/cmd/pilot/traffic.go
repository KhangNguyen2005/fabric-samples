// SPDX-License-Identifier: Apache-2.0
package main

import (
	"context"
	"net"
	"sync"
	"sync/atomic"

	"google.golang.org/grpc/stats"
)

type attemptContextKey struct{}

type rpcBytes struct {
	Sent     int64 `json:"grpc_request_bytes"`
	Received int64 `json:"grpc_response_bytes"`
}

// Per-RPC attribution remains valid when transactions share an HTTP/2 connection.
// These lengths include gRPC message framing, excluding HTTP/2 and TLS overhead.
type trafficMeter struct {
	tx  atomic.Int64
	rx  atomic.Int64
	mu  sync.Mutex
	rpc map[string]rpcBytes
}

type trafficConn struct {
	net.Conn
	meter *trafficMeter
}

func (c *trafficConn) Read(p []byte) (int, error) {
	n, err := c.Conn.Read(p)
	c.meter.rx.Add(int64(n))
	return n, err
}

func (c *trafficConn) Write(p []byte) (int, error) {
	n, err := c.Conn.Write(p)
	c.meter.tx.Add(int64(n))
	return n, err
}

// Wrap the raw socket before TLS: totals include TLS and HTTP/2 bytes, but not
// TCP/IP headers, ACKs, or retransmissions. This is client-to-Gateway traffic.
func (m *trafficMeter) dial(ctx context.Context, address string) (net.Conn, error) {
	conn, err := (&net.Dialer{}).DialContext(ctx, "tcp", address)
	if err != nil {
		return nil, err
	}
	return &trafficConn{Conn: conn, meter: m}, nil
}

func (m *trafficMeter) TagRPC(ctx context.Context, _ *stats.RPCTagInfo) context.Context   { return ctx }
func (m *trafficMeter) TagConn(ctx context.Context, _ *stats.ConnTagInfo) context.Context { return ctx }
func (m *trafficMeter) HandleConn(context.Context, stats.ConnStats)                       {}
func (m *trafficMeter) HandleRPC(ctx context.Context, event stats.RPCStats) {
	id, _ := ctx.Value(attemptContextKey{}).(string)
	if id == "" {
		return
	}
	m.mu.Lock()
	defer m.mu.Unlock()
	if m.rpc == nil {
		m.rpc = map[string]rpcBytes{}
	}
	b := m.rpc[id]
	switch e := event.(type) {
	case *stats.OutPayload:
		b.Sent += int64(e.WireLength)
	case *stats.InPayload:
		b.Received += int64(e.WireLength)
	default:
		return
	}
	m.rpc[id] = b
}

func (m *trafficMeter) forAttempt(id string) rpcBytes {
	m.mu.Lock()
	defer m.mu.Unlock()
	return m.rpc[id]
}
