# Post-Quantum Fabric Microbenchmark & Block-Space Comparison

- **Baseline classical scheme:** `ECDSA-P256`
- **Aggregated proof size (Labrador/SNARK model):** `36,864` bytes (`36.00` KiB)
- **Aggregation scope:** `per-tx` | **Peer registry index:** `4` bytes/endorser
- **Base non-crypto tx payload:** `1,024` bytes | **Block header:** `256` bytes

## 1. Primitive Microbenchmarks (BCCSP `sw`, 1 KiB payload)

| Algorithm | Family | NIST Lvl | KeyGen | Sign | Verify | PK (B) | SK (B) | Sig (B) | Cert DER (B) | MSP ID (B) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| ECDSA-P256 | classical | 1 | 20.75 us | 54.24 us | 108.17 us | 32 | 32 | 70 | 530 | 786 |
| Ed25519 | classical | 1 | 21.98 us | 31.14 us | 64.14 us | 32 | 64 | 64 | 484 | 725 |
| MLDSA44 | ml-dsa | 2 | 94.57 us | 78.19 us | 41.17 us | 1,312 | 2,560 | 2,420 | 1,883 | 2,618 |
| MLDSA65 | ml-dsa | 3 | 195.11 us | 94.96 us | 57.73 us | 1,952 | 4,032 | 3,309 | 2,523 | 3,483 |
| MLDSA87 | ml-dsa | 5 | 246.94 us | 245.20 us | 80.89 us | 2,592 | 4,896 | 4,627 | 3,162 | 4,348 |
| SLH-DSA-SHA2-128s | slh-dsa | 1 | 76.06 ms | 2680.94 ms | 455.71 us | 32 | 64 | 7,856 | 591 | 867 |
| SLH-DSA-SHA2-128f | slh-dsa | 1 | 839.36 us | 20.91 ms | 1.20 ms | 32 | 64 | 17,088 | 591 | 867 |
| SLH-DSA-SHAKE-128f | slh-dsa | 1 | 2.32 ms | 55.89 ms | 3.81 ms | 32 | 64 | 17,088 | 590 | 867 |

## 2. Per-Transaction Overhead Across the 4 Architectures

| Scheme | Endorsers (N) | Architecture | Crypto Bytes/Tx | Total Bytes/Tx | Ratio vs Classical | Committer Verify |
| --- | ---: | --- | ---: | ---: | ---: | ---: |
| ECDSA-P256 | 1 | baseline-classical | 1,712 | 2,736 | 1.00x | 216.34 us |
| ECDSA-P256 | 2 | baseline-classical | 2,568 | 3,592 | 1.00x | 324.51 us |
| ECDSA-P256 | 3 | baseline-classical | 3,424 | 4,448 | 1.00x | 432.67 us |
| ECDSA-P256 | 5 | baseline-classical | 5,136 | 6,160 | 1.00x | 649.01 us |
| ECDSA-P256 | 10 | baseline-classical | 9,416 | 10,440 | 1.00x | 1.19 ms |
| MLDSA44 | 1 | pq-unaggregated | 10,076 | 11,100 | 5.89x | 82.35 us |
| MLDSA44 | 1 | pq-aggregated | 44,520 | 45,544 | 26.00x | 4.04 ms |
| MLDSA44 | 1 | pq-aggregated-peer-registry | 41,906 | 42,930 | 24.48x | 4.04 ms |
| MLDSA44 | 2 | pq-unaggregated | 15,114 | 16,138 | 5.89x | 123.52 us |
| MLDSA44 | 2 | pq-aggregated | 47,138 | 48,162 | 18.36x | 4.04 ms |
| MLDSA44 | 2 | pq-aggregated-peer-registry | 41,910 | 42,934 | 16.32x | 4.04 ms |
| MLDSA44 | 3 | pq-unaggregated | 20,152 | 21,176 | 5.89x | 164.69 us |
| MLDSA44 | 3 | pq-aggregated | 49,756 | 50,780 | 14.53x | 4.04 ms |
| MLDSA44 | 3 | pq-aggregated-peer-registry | 41,914 | 42,938 | 12.24x | 4.04 ms |
| MLDSA44 | 5 | pq-unaggregated | 30,228 | 31,252 | 5.89x | 247.04 us |
| MLDSA44 | 5 | pq-aggregated | 54,992 | 56,016 | 10.71x | 4.04 ms |
| MLDSA44 | 5 | pq-aggregated-peer-registry | 41,922 | 42,946 | 8.16x | 4.04 ms |
| MLDSA44 | 10 | pq-unaggregated | 55,418 | 56,442 | 5.89x | 452.90 us |
| MLDSA44 | 10 | pq-aggregated | 68,082 | 69,106 | 7.23x | 4.04 ms |
| MLDSA44 | 10 | pq-aggregated-peer-registry | 41,942 | 42,966 | 4.45x | 4.04 ms |
| MLDSA65 | 1 | pq-unaggregated | 13,584 | 14,608 | 7.93x | 115.47 us |
| MLDSA65 | 1 | pq-aggregated | 47,139 | 48,163 | 27.53x | 4.06 ms |
| MLDSA65 | 1 | pq-aggregated-peer-registry | 43,660 | 44,684 | 25.50x | 4.06 ms |
| MLDSA65 | 2 | pq-unaggregated | 20,376 | 21,400 | 7.93x | 173.20 us |
| MLDSA65 | 2 | pq-aggregated | 50,622 | 51,646 | 19.71x | 4.06 ms |
| MLDSA65 | 2 | pq-aggregated-peer-registry | 43,664 | 44,688 | 17.00x | 4.06 ms |
| MLDSA65 | 3 | pq-unaggregated | 27,168 | 28,192 | 7.93x | 230.93 us |
| MLDSA65 | 3 | pq-aggregated | 54,105 | 55,129 | 15.80x | 4.06 ms |
| MLDSA65 | 3 | pq-aggregated-peer-registry | 43,668 | 44,692 | 12.75x | 4.06 ms |
| MLDSA65 | 5 | pq-unaggregated | 40,752 | 41,776 | 7.93x | 346.40 us |
| MLDSA65 | 5 | pq-aggregated | 61,071 | 62,095 | 11.89x | 4.06 ms |
| MLDSA65 | 5 | pq-aggregated-peer-registry | 43,676 | 44,700 | 8.50x | 4.06 ms |
| MLDSA65 | 10 | pq-unaggregated | 74,712 | 75,736 | 7.93x | 635.06 us |
| MLDSA65 | 10 | pq-aggregated | 78,486 | 79,510 | 8.34x | 4.06 ms |
| MLDSA65 | 10 | pq-aggregated-peer-registry | 43,696 | 44,720 | 4.64x | 4.06 ms |
| MLDSA87 | 1 | pq-unaggregated | 17,950 | 18,974 | 10.48x | 161.79 us |
| MLDSA87 | 1 | pq-aggregated | 50,187 | 51,211 | 29.31x | 4.08 ms |
| MLDSA87 | 1 | pq-aggregated-peer-registry | 45,843 | 46,867 | 26.78x | 4.08 ms |
| MLDSA87 | 2 | pq-unaggregated | 26,925 | 27,949 | 10.48x | 242.68 us |
| MLDSA87 | 2 | pq-aggregated | 54,535 | 55,559 | 21.24x | 4.08 ms |
| MLDSA87 | 2 | pq-aggregated-peer-registry | 45,847 | 46,871 | 17.85x | 4.08 ms |
| MLDSA87 | 3 | pq-unaggregated | 35,900 | 36,924 | 10.48x | 323.57 us |
| MLDSA87 | 3 | pq-aggregated | 58,883 | 59,907 | 17.20x | 4.08 ms |
| MLDSA87 | 3 | pq-aggregated-peer-registry | 45,851 | 46,875 | 13.39x | 4.08 ms |
| MLDSA87 | 5 | pq-unaggregated | 53,850 | 54,874 | 10.48x | 485.36 us |
| MLDSA87 | 5 | pq-aggregated | 67,579 | 68,603 | 13.16x | 4.08 ms |
| MLDSA87 | 5 | pq-aggregated-peer-registry | 45,859 | 46,883 | 8.93x | 4.08 ms |
| MLDSA87 | 10 | pq-unaggregated | 98,725 | 99,749 | 10.48x | 889.83 us |
| MLDSA87 | 10 | pq-aggregated | 89,319 | 90,343 | 9.49x | 4.08 ms |
| MLDSA87 | 10 | pq-aggregated-peer-registry | 45,879 | 46,903 | 4.87x | 4.08 ms |
| SLH-DSA-SHA2-128s | 1 | pq-unaggregated | 17,446 | 18,470 | 10.19x | 911.42 us |
| SLH-DSA-SHA2-128s | 1 | pq-aggregated | 46,454 | 47,478 | 27.13x | 4.46 ms |
| SLH-DSA-SHA2-128s | 1 | pq-aggregated-peer-registry | 45,591 | 46,615 | 26.63x | 4.46 ms |
| SLH-DSA-SHA2-128s | 2 | pq-unaggregated | 26,169 | 27,193 | 10.19x | 1.37 ms |
| SLH-DSA-SHA2-128s | 2 | pq-aggregated | 47,321 | 48,345 | 18.43x | 4.46 ms |
| SLH-DSA-SHA2-128s | 2 | pq-aggregated-peer-registry | 45,595 | 46,619 | 17.76x | 4.46 ms |
| SLH-DSA-SHA2-128s | 3 | pq-unaggregated | 34,892 | 35,916 | 10.19x | 1.82 ms |
| SLH-DSA-SHA2-128s | 3 | pq-aggregated | 48,188 | 49,212 | 14.07x | 4.46 ms |
| SLH-DSA-SHA2-128s | 3 | pq-aggregated-peer-registry | 45,599 | 46,623 | 13.32x | 4.46 ms |
| SLH-DSA-SHA2-128s | 5 | pq-unaggregated | 52,338 | 53,362 | 10.19x | 2.73 ms |
| SLH-DSA-SHA2-128s | 5 | pq-aggregated | 49,922 | 50,946 | 9.72x | 4.46 ms |
| SLH-DSA-SHA2-128s | 5 | pq-aggregated-peer-registry | 45,607 | 46,631 | 8.88x | 4.46 ms |
| SLH-DSA-SHA2-128s | 10 | pq-unaggregated | 95,953 | 96,977 | 10.19x | 5.01 ms |
| SLH-DSA-SHA2-128s | 10 | pq-aggregated | 54,257 | 55,281 | 5.76x | 4.46 ms |
| SLH-DSA-SHA2-128s | 10 | pq-aggregated-peer-registry | 45,627 | 46,651 | 4.85x | 4.46 ms |
| SLH-DSA-SHA2-128f | 1 | pq-unaggregated | 35,910 | 36,934 | 20.98x | 2.40 ms |
| SLH-DSA-SHA2-128f | 1 | pq-aggregated | 55,686 | 56,710 | 32.53x | 5.20 ms |
| SLH-DSA-SHA2-128f | 1 | pq-aggregated-peer-registry | 54,823 | 55,847 | 32.02x | 5.20 ms |
| SLH-DSA-SHA2-128f | 2 | pq-unaggregated | 53,865 | 54,889 | 20.98x | 3.59 ms |
| SLH-DSA-SHA2-128f | 2 | pq-aggregated | 56,553 | 57,577 | 22.02x | 5.20 ms |
| SLH-DSA-SHA2-128f | 2 | pq-aggregated-peer-registry | 54,827 | 55,851 | 21.35x | 5.20 ms |
| SLH-DSA-SHA2-128f | 3 | pq-unaggregated | 71,820 | 72,844 | 20.98x | 4.79 ms |
| SLH-DSA-SHA2-128f | 3 | pq-aggregated | 57,420 | 58,444 | 16.77x | 5.20 ms |
| SLH-DSA-SHA2-128f | 3 | pq-aggregated-peer-registry | 54,831 | 55,855 | 16.01x | 5.20 ms |
| SLH-DSA-SHA2-128f | 5 | pq-unaggregated | 107,730 | 108,754 | 20.98x | 7.19 ms |
| SLH-DSA-SHA2-128f | 5 | pq-aggregated | 59,154 | 60,178 | 11.52x | 5.20 ms |
| SLH-DSA-SHA2-128f | 5 | pq-aggregated-peer-registry | 54,839 | 55,863 | 10.68x | 5.20 ms |
| SLH-DSA-SHA2-128f | 10 | pq-unaggregated | 197,505 | 198,529 | 20.98x | 13.17 ms |
| SLH-DSA-SHA2-128f | 10 | pq-aggregated | 63,489 | 64,513 | 6.74x | 5.20 ms |
| SLH-DSA-SHA2-128f | 10 | pq-aggregated-peer-registry | 54,859 | 55,883 | 5.83x | 5.20 ms |
| SLH-DSA-SHAKE-128f | 1 | pq-unaggregated | 35,910 | 36,934 | 20.98x | 7.63 ms |
| SLH-DSA-SHAKE-128f | 1 | pq-aggregated | 55,686 | 56,710 | 32.53x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 1 | pq-aggregated-peer-registry | 54,823 | 55,847 | 32.02x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 2 | pq-unaggregated | 53,865 | 54,889 | 20.98x | 11.44 ms |
| SLH-DSA-SHAKE-128f | 2 | pq-aggregated | 56,553 | 57,577 | 22.02x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 2 | pq-aggregated-peer-registry | 54,827 | 55,851 | 21.35x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 3 | pq-unaggregated | 71,820 | 72,844 | 20.98x | 15.26 ms |
| SLH-DSA-SHAKE-128f | 3 | pq-aggregated | 57,420 | 58,444 | 16.77x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 3 | pq-aggregated-peer-registry | 54,831 | 55,855 | 16.01x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 5 | pq-unaggregated | 107,730 | 108,754 | 20.98x | 22.88 ms |
| SLH-DSA-SHAKE-128f | 5 | pq-aggregated | 59,154 | 60,178 | 11.52x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 5 | pq-aggregated-peer-registry | 54,839 | 55,863 | 10.68x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 10 | pq-unaggregated | 197,505 | 198,529 | 20.98x | 41.96 ms |
| SLH-DSA-SHAKE-128f | 10 | pq-aggregated | 63,489 | 64,513 | 6.74x | 7.81 ms |
| SLH-DSA-SHAKE-128f | 10 | pq-aggregated-peer-registry | 54,859 | 55,883 | 5.83x | 7.81 ms |

## 3. Aggregation Break-Even & Peer Registry Savings

| PQ Scheme | Sig (B) | MSP Cert (B) | Per-Tx Break-Even N (c) | Per-Tx Break-Even N (d) | Block Break-Even B*N (c) | Block Break-Even B*N (d) | Cert Savings/Endorser (B) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| MLDSA44 | 2,420 | 2,618 | 16 | 8 | 16 | 8 | 2,614 |
| MLDSA65 | 3,309 | 3,483 | 12 | 6 | 12 | 6 | 3,479 |
| MLDSA87 | 4,627 | 4,348 | 8 | 5 | 8 | 5 | 4,344 |
| SLH-DSA-SHA2-128s | 7,856 | 867 | 5 | 5 | 5 | 5 | 863 |
| SLH-DSA-SHA2-128f | 17,088 | 867 | 3 | 3 | 3 | 3 | 863 |
| SLH-DSA-SHAKE-128f | 17,088 | 867 | 3 | 3 | 3 | 3 | 863 |

## 4. Block-Space Snapshot (500 txs/block, N=3 endorsers)

| Scheme | Architecture | Block Crypto (KiB) | Block Total (KiB) | Batch-Agg Crypto (KiB) | Committer Verify (ms) |
| --- | --- | ---: | ---: | ---: | ---: |
| ECDSA-P256 | baseline-classical | 1,671.9 | 2,172.1 | 1,671.9 | 216.34 |
| MLDSA44 | pq-unaggregated | 9,839.8 | 10,340.1 | 9,839.8 | 82.35 |
| MLDSA44 | pq-aggregated | 24,294.9 | 24,795.2 | 6,330.9 | 2020.59 |
| MLDSA44 | pq-aggregated-peer-registry | 20,465.8 | 20,966.1 | 2,501.8 | 2020.66 |
| MLDSA65 | pq-unaggregated | 13,265.6 | 13,765.9 | 13,265.6 | 115.47 |
| MLDSA65 | pq-aggregated | 26,418.5 | 26,918.7 | 8,454.5 | 2028.87 |
| MLDSA65 | pq-aggregated-peer-registry | 21,322.3 | 21,822.5 | 3,358.3 | 2028.94 |
| MLDSA87 | pq-unaggregated | 17,529.3 | 18,029.5 | 17,529.3 | 161.79 |
| MLDSA87 | pq-aggregated | 28,751.5 | 29,251.7 | 10,787.5 | 2040.45 |
| MLDSA87 | pq-aggregated-peer-registry | 22,388.2 | 22,888.4 | 4,424.2 | 2040.52 |
| SLH-DSA-SHA2-128s | pq-unaggregated | 17,037.1 | 17,537.4 | 17,037.1 | 911.42 |
| SLH-DSA-SHA2-128s | pq-aggregated | 23,529.3 | 24,029.5 | 5,565.3 | 2227.85 |
| SLH-DSA-SHA2-128s | pq-aggregated-peer-registry | 22,265.1 | 22,765.4 | 4,301.1 | 2227.93 |
| SLH-DSA-SHA2-128f | pq-unaggregated | 35,068.4 | 35,568.6 | 35,068.4 | 2395.16 |
| SLH-DSA-SHA2-128f | pq-aggregated | 28,037.1 | 28,537.4 | 10,073.1 | 2598.79 |
| SLH-DSA-SHA2-128f | pq-aggregated-peer-registry | 26,772.9 | 27,273.2 | 8,808.9 | 2598.86 |
| SLH-DSA-SHAKE-128f | pq-unaggregated | 35,068.4 | 35,568.6 | 35,068.4 | 7628.31 |
| SLH-DSA-SHAKE-128f | pq-aggregated | 28,037.1 | 28,537.4 | 10,073.1 | 3907.08 |
| SLH-DSA-SHAKE-128f | pq-aggregated-peer-registry | 26,772.9 | 27,273.2 | 8,808.9 | 3907.15 |
