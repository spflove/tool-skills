#!/usr/bin/expect -f
# dcu_check.sh — 跳板机 / 直连 两种模式 (expect 脚本)
#
# 实际是 Tcl/expect 脚本（用 .sh 后缀保留只是为了和 SKILL.md 里其它脚本风格一致）
#
# 用法（由 dcu_cli.py run 自动调用，一般无需手动执行）：
#     dcu_cli.py run jump <SHEET_ID> <IP_LIST> <TOTP>
#     dcu_cli.py run direct <SHEET_ID> <IP_LIST>
#
# 需要的 env vars（dcu_cli.py creds 导出 + run 补充）：
#     MODE                       "jump"（走跳板机，要 TOTP）或 "direct"（内网直连，无 TOTP）
#     SHEET_ID                   当前集群的 sheet_id（用来定位 env var）
#     NODE_LIST                  逗号分隔的 IP 列表
#
#     --- MODE=jump ---
#     JUMP_<sheet_id>_PASSWORD   跳板机静态密码
#     JUMP_<sheet_id>_HOST       跳板机 IP
#     JUMP_<sheet_id>_PORT       跳板机端口（默认 22）
#     JUMP_<sheet_id>_USER       跳板机登录用户名
#     TOTP_CODE                  6 位动态验证码（**每次跑由弹窗收集，不落盘**）
#
#     --- MODE=direct ---
#     TARGET_<sheet_id>_HOST     直连目标（一般是网段首 IP 或任一节点 IP）
#     TARGET_<sheet_id>_PORT     22
#     TARGET_<sheet_id>_USER     节点用户名
#     TARGET_<sheet_id>_PASSWORD 节点密码
#     (注意：scp/ssh 都连到 TARGET_HOST；check_dcu.py 跑 -N "<nodes>" 多节点模式)
#
# 行为：
#     1) scp 本目录的 check_dcu.py → 跳板机（或直连节点）的 /tmp/check_dcu.py
#     2) ssh 跳板机（或直连）→ python3 /tmp/check_dcu.py -N "<nodes>"
#     3) 把 check_dcu.py 的 stdout 原样吐回给调用方

# 整组 nmz(~36) 经 VPN 并行 hy-smi 常超过 120s；可用 DCU_EXPECT_TIMEOUT 覆盖
if {[info exists env(DCU_EXPECT_TIMEOUT)] && $env(DCU_EXPECT_TIMEOUT) ne ""} {
    set timeout $env(DCU_EXPECT_TIMEOUT)
} else {
    set timeout 600
}

# macOS OpenSSH 默认走 askpass，expect 无法交互 TOTP/密码
if {[info exists env(SSH_ASKPASS)]} { unset env(SSH_ASKPASS) }
set env(SSH_ASKPASS_REQUIRE) never
if {[info exists env(DISPLAY)]} { set env(DISPLAY) "" }

# 抑制 expect 自动的 spawn 调试行（避免污染下游的 stdin）
log_user 0

# 自身目录
set script_dir [file dirname [file normalize [info script]]]

# ── 读 MODE 必填 ──
if {![info exists env(MODE)] || $env(MODE) eq ""} {
    puts stderr "ERROR: MODE 未设置（jump 或 direct）"
    exit 1
}
set MODE $env(MODE)
if {$MODE ne "jump" && $MODE ne "direct"} {
    puts stderr "ERROR: MODE 必须是 'jump' 或 'direct'，当前: $MODE"
    exit 1
}

# ── 读 SHEET_ID 必填 ──
if {![info exists env(SHEET_ID)]} {
    puts stderr "ERROR: SHEET_ID 未设置"
    exit 1
}
set sheet_id $env(SHEET_ID)
set key [regsub -all {[^a-zA-Z0-9_]} $sheet_id "_"]

# ── 按 MODE 选凭据前缀（jump 用 JUMP_*，direct 用 TARGET_*） ──
if {$MODE eq "jump"} {
    set prefix "JUMP"
} else {
    set prefix "TARGET"
    # direct 模式：TARGET_* 优先，回退到 JUMP_*（用户/密码同跳板机）
    # TARGET_HOST 不设时用 NODE_LIST 第一个 IP
    set fallback_prefix "JUMP"
}

# 间接拿 env var
foreach var {PASSWORD HOST PORT USER} {
    set env_name "${prefix}_${key}_${var}"
    if {[info exists env($env_name)] && $env($env_name) ne ""} {
        set $var $env($env_name)
    } elseif {$MODE eq "direct" && $var ne "HOST"} {
        # direct 模式回退到 JUMP_*（但 HOST 不回退，用 NODE_LIST 第一 IP）
        set fb_name "${fallback_prefix}_${key}_${var}"
        if {[info exists env($fb_name)] && $env($fb_name) ne ""} {
            set $var $env($fb_name)
        } else {
            set $var ""
        }
    } else {
        set $var ""
    }
}

# NODE_LIST 早读（可能要用第一个 IP 做 HOST）
if {![info exists env(NODE_LIST)] || $env(NODE_LIST) eq ""} {
    puts stderr "ERROR: NODE_LIST 未设置"
    exit 4
}
set nodes $env(NODE_LIST)

# port 缺省 22
if {$PORT eq ""} { set PORT 22 }

# direct 模式 HOST 缺省用 NODE_LIST 第一个 IP
if {$MODE eq "direct" && $HOST eq ""} {
    set first_ip [lindex [split $nodes ","] 0]
    if {$first_ip ne ""} {
        set HOST $first_ip
        puts stderr "\[notice\] TARGET_HOST 未设置，使用 NODE_LIST 第一个 IP: $HOST"
    }
}

# 必填项校验
foreach v [list PASSWORD USER] {
    if {[set $v] eq ""} {
        puts stderr "ERROR: ${prefix}_${key}_${v} 未设置（且无 JUMP_* 回退）"
        exit 2
    }
}
if {$HOST eq ""} {
    puts stderr "ERROR: ${prefix}_${key}_HOST 未设置（且 NODE_LIST 为空, 无法选直连目标）"
    exit 2
}

# TOTP_CODE 仅 jump 模式必填
if {$MODE eq "jump"} {
    if {![info exists env(TOTP_CODE)] || $env(TOTP_CODE) eq ""} {
        puts stderr "ERROR: TOTP_CODE 未设置（jump 模式每次跑需从弹窗收 6 位码）"
        exit 3
    }
    set totp $env(TOTP_CODE)
}

set local_script "$script_dir/check_dcu.py"
if {![file exists $local_script]} {
    puts stderr "ERROR: 找不到 $local_script"
    exit 5
}

set ssh_opts "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR"
set ctrl_path ""
if {$MODE eq "jump"} {
    set ssh_opts "$ssh_opts -o PreferredAuthentications=keyboard-interactive,password -o PubkeyAuthentication=no"
    set ctrl_path "/tmp/dcu_jump_[pid].sock"
    set ssh_opts "$ssh_opts -o ControlMaster=auto -o ControlPath=$ctrl_path -o ControlPersist=120"
}

# ── expect 模式选择 ──
# jump 模式：等 TOTP/密码 提示
# direct 模式：只等 yes/no(指纹) + 密码（节点可能 passwordless 自动登录）

if {$MODE eq "jump"} {
    # ── Step 1: scp check_dcu.py 到跳板机的 /tmp ──
    puts stderr "\[scp\] $local_script → ${USER}@${HOST}:/tmp/check_dcu.py"
    spawn scp -P $PORT {*}$ssh_opts $local_script ${USER}@${HOST}:/tmp/check_dcu.py

    set scp_done 0
    expect {
        "Verification code:" { send "$totp\r"; exp_continue }
        "verification code:" { send "$totp\r"; exp_continue }
        "TOTP code:"          { send "$totp\r"; exp_continue }
        "TOTP:"               { send "$totp\r"; exp_continue }
        "Authenticator code:" { send "$totp\r"; exp_continue }
        "authenticator code:" { send "$totp\r"; exp_continue }
        "password:"           { send "$PASSWORD\r"; exp_continue }
        "Password:"           { send "$PASSWORD\r"; exp_continue }
        "100%"                { set scp_done 1; exp_continue }
        timeout               { puts stderr "scp timeout (等密码/TOTP 提示超时)"; exit 6 }
        eof
    }
    if {!$scp_done} {
        puts stderr "scp failed (未收到 100% 进度)"
        exit 7
    }

    # ── Step 2: ssh 跳板机跑 check_dcu.py 多节点模式 ──
    puts stderr "\[ssh\] ${USER}@${HOST}: python3 /tmp/check_dcu.py -N \"$nodes\""
    spawn ssh -p $PORT {*}$ssh_opts ${USER}@${HOST} "SSHPASS='$PASSWORD' python3 /tmp/check_dcu.py -N '$nodes'"

    set ssh_output ""
    expect {
        "Verification code:" { send "$totp\r"; exp_continue }
        "verification code:" { send "$totp\r"; exp_continue }
        "TOTP code:"          { send "$totp\r"; exp_continue }
        "TOTP:"               { send "$totp\r"; exp_continue }
        "Authenticator code:" { send "$totp\r"; exp_continue }
        "authenticator code:" { send "$totp\r"; exp_continue }
        "password:"           { send "$PASSWORD\r"; exp_continue }
        "Password:"           { send "$PASSWORD\r"; exp_continue }
        timeout               { puts stderr "ssh timeout (等密码/TOTP 提示超时)"; exit 8 }
        eof                    { set ssh_output $expect_out(buffer) }
    }
    puts -nonewline $ssh_output

    if {$ctrl_path ne ""} {
        catch {spawn ssh -o ControlPath=$ctrl_path -O exit ${USER}@${HOST}}
    }

} else {
    # MODE=direct — 内网直连，无 TOTP
    # 处理 yes/no 指纹 + 密码（也支持 passwordless 自动登录的情况）

    # ── Step 1: scp check_dcu.py 到目标节点 ──
    puts stderr "\[scp\] $local_script → ${USER}@${HOST}:/tmp/check_dcu.py"
    spawn scp -P $PORT {*}$ssh_opts $local_script ${USER}@${HOST}:/tmp/check_dcu.py

    set scp_done 0
    expect {
        "yes/no"             { send "yes\r"; exp_continue }
        "Are you sure"       { send "yes\r"; exp_continue }
        "password:"          { send "$PASSWORD\r"; exp_continue }
        "Password:"          { send "$PASSWORD\r"; exp_continue }
        "100%"               { set scp_done 1; exp_continue }
        timeout              { puts stderr "scp timeout"; exit 6 }
        eof
    }
    if {!$scp_done} {
        puts stderr "scp failed (未收到 100% 进度)"
        exit 7
    }

    # ── Step 2: ssh 直连节点跑 check_dcu.py 多节点模式 ──
    puts stderr "\[ssh\] ${USER}@${HOST}: python3 /tmp/check_dcu.py -N \"$nodes\""
    spawn ssh -p $PORT {*}$ssh_opts ${USER}@${HOST} "SSHPASS='$PASSWORD' python3 /tmp/check_dcu.py -N '$nodes'"

    set ssh_output ""
    expect {
        "yes/no"             { send "yes\r"; exp_continue }
        "Are you sure"       { send "yes\r"; exp_continue }
        "password:"          { send "$PASSWORD\r"; exp_continue }
        "Password:"          { send "$PASSWORD\r"; exp_continue }
        timeout              { puts stderr "ssh timeout"; exit 8 }
        eof                   { set ssh_output $expect_out(buffer) }
    }
    puts -nonewline $ssh_output
}
