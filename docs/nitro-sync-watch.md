# Nitro 节点同步采集

同一份 `scripts/nitro-sync-watch.py` 放到每台 Linux 节点。需要 Python 3.8+；
只有指定 `--container` 时才需要 Docker 读取权限。脚本读取本地 JSON-RPC、
Prometheus 和主机资源；不会开 pprof、重启容器、修改节点配置或发送交易。
本地及参考 RPC 需要支持同一批 JSON-RPC 查询 `eth_chainId` 和
`eth_getBlockByNumber("latest", false)`。使用可直连的内网地址，
不使用会负载均衡到同一组节点的域名。不要开放 metrics 给公网。

每台机器分别填写：

- `--node`：独立节点名；`--role`：`sequencer`、`poster`、`validator`、`rpc` 或 `relay`。
- `--chain-id`：Deriw 生产 L3 为 `2886`；测试网或 Dev 使用其各自的 chain ID。
- `--rpc`：本机 Nitro RPC 的宿主机端口；`--metrics`：同一个容器的宿主机 metrics。
- `--ref`：建议 2 个不同节点的直连端点，优先实际 sequencer 和一台独立健康节点。监控 sequencer 本身时改用两台其他节点。选用 2–3 个参考时，至少两个参考领先才会按其共同支持的高度判定；只有一个参考可用时保留比较并显示 `ref_count=1`，结论需交叉核对。参考链 ID 不符的响应不会参与比较。
- `--data-path`：宿主机实际数据库挂载目录；例如 `/data/node/config`。如果是 overlay 或某些网络盘，可能只有空间没有块设备延迟。容器资源详细计数对应 cgroup v2；缺少字段表示不可用。
- `--container`：Docker 容器名，尽量使用重建后仍相同的名字；不填就只采 RPC、metrics 和主机资源。
- 正常每 5 秒采样，连续两个样本达到 3 块才打开事件。瞬时差值仍在原始样本里。可用 `--interval 2 --timeout 1.5` 捕获较短的顿挫。`--idle-seconds 120` 会记录所有可见端点在两分钟内均不出块的情况；安静的测试链可用 `--idle-seconds 0` 关闭这类事件。

启动示例（替换容器名、数据路径和两个参考节点的直连 URL）：

```bash
NODE=$(hostname -s)
OUT=/var/tmp/nitro-sync-watch/"$NODE"
nohup python3 -B /data/scripts/nitro-sync-watch.py watch \
  --node "$NODE" --role rpc --chain-id 2886 \
  --rpc http://127.0.0.1:8449 \
  --metrics http://127.0.0.1:6070/debug/metrics/prometheus \
  --ref sequencer=http://SEQUENCER_IP:8449 \
  --ref peer=http://OTHER_NODE_IP:8449 \
  --container node-nitro-1 --data-path /data/node/config --out "$OUT" \
  </dev/null >"/var/tmp/nitro-sync-watch-$NODE.log" 2>&1 &
echo "WATCH_PID=$! OUT=$OUT"
```

将脚本放入现有服务管理器可实现开机自启；`nohup` 只保证退出 SSH 不打断。
如只想预检，先去掉 `nohup` 和后台符号，增加 `--seconds 20`，确认
`summary.json` 有两份参考高度、`metrics_error` 为 null、数据盘设备映射正确。
同一个输出目录只能有一个采集进程启动；目录自动创建为 0700。

查看本机或集中复制后的多节点报告：

```bash
python3 -B /data/scripts/nitro-sync-watch.py report --hours 24 "$OUT"
python3 -B /data/scripts/nitro-sync-watch.py report --hours 24 /path/to/collected/node-*
```

`summary.json` 有最新状态、两端高度、RPC RTT、gap、主机和容器资源及活跃事件。
`samples-*.jsonl` 每行一个样本，每小时滚动；`events-*.jsonl` 保存开始和恢复时间。
`incident-*-before.json` 和 `incident-*-end.json` 保存对应时点前约一分钟的样本。
持续采集还会保留恢复后的数据。Docker 诊断文件只保留事件标签和时间，不保存原始日志行：
每次抓取最近 90 秒且最多检查 1,500 行。日志很密时看 `first_retained_log`
判断实际覆盖区间。样本和事件按默认 72 小时轮转；关闭的样本段最多约 512 MiB，
事件上下文另限约 128 MiB，清理每五分钟进行。建议六台主机同步 NTP，文件时间同时
提供 epoch 和新加坡时间。

常见数据特征：

- 只有本机落后且 feed 从有连接变成 0、出现重连日志：优先查 feed 链路。
- feed 仍在而 `estimated_pending_execution` 增加：查执行追块；再用磁盘读写延迟、I/O PSI 和 CPU 限流区分资源压力。
- Pebble 写停顿计数上升，且 L0/compaction debt 同时走高：优先看数据库写停顿，比较本机与其他节点的同一时段。
  `l2chaindata_compact_pacing_*` 同时保留在新采样里：`output` 是输出字节，`wait` 是经过限速器的累计纳秒，
  `bypass` 是绕过或取消限速等待的次数。按同一 Nitro 实例的相邻样本求差；`bypass` 不等于停写次数。
- 只有 `local_rpc_failed` 且 metrics 的 `chain_head_block` 继续走：优先查本机 HTTP RPC，而不是直接认定链没同步。
- `reference_height_disagreement`、`reference_hash_disagreement` 表示参考节点有分歧；`no_head_progress` 也可能只是链上没有交易。
- 容器重启、内存不足或 CPU 节流信号只用于定位，不能仅凭一次采样归因。只有同高度区块才能比较哈希。
