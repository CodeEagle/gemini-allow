#!/usr/bin/env bash
set -euo pipefail

# build.sh: 编译 Swift 源码并使用持久锁定的证书 SHA-1 指纹与固定 identifier 签名
#
# 指纹解析与防覆盖优先级（对齐 ~/.local/bin/gemini-allow-rebuild）：
#   ① 环境变量 GEMINI_ALLOW_SIGN_HASH
#   ② 若目标 ${OUT} 已存在且包含持久证书 leaf hash，强制锁定该指纹（严禁用其他证书或 ad-hoc 覆盖）
#   ③ ~/.local/share/gemini-allow-sign/cert.pem 的 SHA-1 指纹（只读读取，绝不写入该目录）
#   ④ security find-identity -p codesigning "${KEYCHAIN}"（不带 -v，避免自签名证书被系统策略过滤返回 0 valid identities）
#   ⑤ 以上均不存在时，调用 setup-cert.sh 导入仓库内置固定 config/gemini-allow-local-code-sign.p12

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SRC="${ROOT_DIR}/sources/gemini-allow.swift"

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"
if [[ -z "${REAL_HOME}" && "${HOME}" == *"/.gemini/users/"* ]]; then
    REAL_HOME="${HOME%%/.gemini/users/*}"
fi
REAL_HOME="${REAL_HOME:-${HOME}}"

OUT_DIR="${1:-${REAL_HOME}/.local/bin}"
OUT="${OUT_DIR}/gemini-allow"
TMP_OUT="${OUT}.tmp.$$"
SIGN_ID="gemini-allow-local-code-sign"
IDENT="local.gemini-allow"
KEYCHAIN="${KEYCHAIN:-${REAL_HOME}/Library/Keychains/login.keychain-db}"
LOCKED_CERT_PEM="${GEMINI_ALLOW_LOCKED_CERT_PEM:-${REAL_HOME}/.local/share/gemini-allow-sign/cert.pem}"
BUNDLED_SHA1_FILE="${ROOT_DIR}/config/gemini-allow-local-code-sign.sha1"

normalize_sha1() {
    printf '%s' "${1:-}" | tr -d ' :	\r\n' | tr 'a-f' 'A-F'
}

extract_binary_leaf_hash() {
    local bin_path="${1}"
    if [[ ! -f "${bin_path}" ]]; then
        return 0
    fi
    local dr_text=""
    dr_text="$(codesign -d -r- "${bin_path}" 2>&1 || true)"
    local dr_hash=""
    dr_hash="$(printf '%s\n' "${dr_text}" \
        | sed -nE 's/.*certificate leaf = H"([0-9a-fA-F]{40})".*/\1/p' \
        | head -n 1 \
        | tr 'a-f' 'A-F')"
    if [[ "${dr_hash}" =~ ^[0-9A-F]{40}$ ]]; then
        printf '%s\n' "${dr_hash}"
        return 0
    fi
    # Fallback for Apple Developer ID / CA-signed binaries whose DR uses subject.OU instead of leaf H"..."
    local cert_dir=""
    cert_dir="$(mktemp -d)"
    if (cd "${cert_dir}" && codesign -d --extract-certificates "${bin_path}" >/dev/null 2>&1) && [[ -f "${cert_dir}/codesign0" ]]; then
        openssl x509 -inform DER -noout -fingerprint -sha1 -in "${cert_dir}/codesign0" 2>/dev/null \
            | sed 's/^.*=//; s/://g' \
            | tr -d ' \t\r\n' \
            | tr 'a-f' 'A-F' || true
    fi
    rm -rf "${cert_dir}"
}

extract_pem_sha1() {
    local pem_path="${1}"
    if [[ ! -r "${pem_path}" ]]; then
        return 0
    fi
    openssl x509 -noout -fingerprint -sha1 -in "${pem_path}" 2>/dev/null \
        | sed 's/^.*=//; s/://g' \
        | tr -d ' \t\r\n' \
        | tr 'a-f' 'A-F' || true
}

find_keychain_sign_hash() {
    local kc_path="${1}"
    local id_out=""
    id_out="$(security find-identity -p codesigning "${kc_path}" 2>/dev/null || true)"
    printf '%s\n' "${id_out}" \
        | grep -F "\"${SIGN_ID}\"" \
        | grep -Eo '[0-9A-Fa-f]{40}' \
        | head -n 1 \
        | tr 'a-f' 'A-F' || true
}

keychain_has_hash() {
    local kc_path="${1}"
    local target_hash="${2}"
    local id_out=""
    id_out="$(security find-identity -p codesigning "${kc_path}" 2>/dev/null || true)"
    printf '%s\n' "${id_out}" | tr 'a-f' 'A-F' | grep -Fq "${target_hash}"
}

EXPECTED_HASH=""
HASH_SOURCE=""

# ① 显式环境变量 GEMINI_ALLOW_SIGN_HASH
if [[ -n "${GEMINI_ALLOW_SIGN_HASH:-}" ]]; then
    CAND_HASH="$(normalize_sha1 "${GEMINI_ALLOW_SIGN_HASH}")"
    if [[ ! "${CAND_HASH}" =~ ^[0-9A-F]{40}$ ]]; then
        echo "错误：GEMINI_ALLOW_SIGN_HASH 格式无效（需 40 位十六进制 SHA-1）：${GEMINI_ALLOW_SIGN_HASH}" >&2
        exit 1
    fi
    EXPECTED_HASH="${CAND_HASH}"
    HASH_SOURCE="env:GEMINI_ALLOW_SIGN_HASH"
fi

# ② 已存在目标二进制 ${OUT} 的持久证书 leaf hash（强锁定，禁止用其他指纹或 ad-hoc 覆盖）
EXISTING_OUT_HASH="$(extract_binary_leaf_hash "${OUT}")"
if [[ "${EXISTING_OUT_HASH}" =~ ^[0-9A-F]{40}$ ]]; then
    if [[ -n "${EXPECTED_HASH}" && "${EXPECTED_HASH}" != "${EXISTING_OUT_HASH}" ]]; then
        echo "错误：当前 ${OUT} 已绑定持久证书指纹 ${EXISTING_OUT_HASH}，拒绝使用不一致的指纹 (${EXPECTED_HASH}) 覆盖以保护 macOS TCC 授权！" >&2
        exit 1
    fi
    EXPECTED_HASH="${EXISTING_OUT_HASH}"
    if [[ -z "${HASH_SOURCE}" ]]; then
        HASH_SOURCE="existing-binary:${OUT}"
    fi
fi

# ③ ~/.local/share/gemini-allow-sign/cert.pem 的 SHA-1
if [[ -z "${EXPECTED_HASH}" ]]; then
    PEM_HASH="$(extract_pem_sha1 "${LOCKED_CERT_PEM}")"
    if [[ "${PEM_HASH}" =~ ^[0-9A-F]{40}$ ]]; then
        EXPECTED_HASH="${PEM_HASH}"
        HASH_SOURCE="cert-pem:${LOCKED_CERT_PEM}"
    fi
fi

# ④ 不带 -v 的 security find-identity -p codesigning "${KEYCHAIN}"
if [[ -z "${EXPECTED_HASH}" ]]; then
    KC_HASH="$(find_keychain_sign_hash "${KEYCHAIN}")"
    if [[ "${KC_HASH}" =~ ^[0-9A-F]{40}$ ]]; then
        EXPECTED_HASH="${KC_HASH}"
        HASH_SOURCE="keychain:${KEYCHAIN}"
    fi
fi

# ⑤ 以上均无时，导入仓库内置固定 config/gemini-allow-local-code-sign.p12
if [[ -z "${EXPECTED_HASH}" ]]; then
    KEYCHAIN="${KEYCHAIN}" "${ROOT_DIR}/scripts/setup-cert.sh" || true
    KC_HASH="$(find_keychain_sign_hash "${KEYCHAIN}")"
    if [[ "${KC_HASH}" =~ ^[0-9A-F]{40}$ ]]; then
        EXPECTED_HASH="${KC_HASH}"
        HASH_SOURCE="setup-cert:${KEYCHAIN}"
    elif [[ -r "${BUNDLED_SHA1_FILE}" ]]; then
        BUNDLED_CAND="$(normalize_sha1 "$(cat "${BUNDLED_SHA1_FILE}")")"
        if [[ "${BUNDLED_CAND}" =~ ^[0-9A-F]{40}$ ]]; then
            EXPECTED_HASH="${BUNDLED_CAND}"
            HASH_SOURCE="bundled-sha1:${BUNDLED_SHA1_FILE}"
        fi
    fi
fi

if [[ ! "${EXPECTED_HASH}" =~ ^[0-9A-F]{40}$ ]]; then
    echo "错误：无法解析有效的 40 位代码签名证书 SHA-1 指纹。" >&2
    echo "为保护 macOS 辅助功能 (TCC) 持久授权不被失效签名覆盖，已中止写入 ${OUT}。" >&2
    echo "请在宿主机终端直接运行：bash ${ROOT_DIR}/scripts/build.sh" >&2
    exit 1
fi

if ! keychain_has_hash "${KEYCHAIN}" "${EXPECTED_HASH}"; then
    echo "错误：当前环境无法在钥匙串 (${KEYCHAIN}) 中访问锁定的代码签名身份 (${EXPECTED_HASH}, 来源: ${HASH_SOURCE})。" >&2
    echo "为保护 macOS 辅助功能 (TCC) 持久授权不被其他证书或 ad-hoc 签名覆盖，已中止写入 ${OUT}。" >&2
    echo "请在宿主机终端直接运行：~/.local/bin/gemini-allow-rebuild 或 bash ${ROOT_DIR}/scripts/build.sh" >&2
    exit 1
fi

mkdir -p "${OUT_DIR}"
trap 'rm -f "${TMP_OUT}"' EXIT

echo "==> 正在编译 gemini-allow..."
xcrun swiftc -O -swift-version 5 -lsqlite3 -o "${TMP_OUT}" "${SRC}"

echo "==> 正在执行离线自检 (--selftest-quota / --selftest-events / --selftest-health / --selftest-model)..."
"${TMP_OUT}" --selftest-quota
"${TMP_OUT}" --selftest-events
"${TMP_OUT}" --selftest-health
"${TMP_OUT}" --selftest-model

echo "==> 正在进行指纹锁定代码签名 (SHA-1: ${EXPECTED_HASH}, 来源: ${HASH_SOURCE}, Identifier: ${IDENT})..."
codesign --force --keychain "${KEYCHAIN}" --sign "${EXPECTED_HASH}" --identifier "${IDENT}" "${TMP_OUT}"

ACTUAL_DR="$(codesign -d -r- "${TMP_OUT}" 2>&1 || true)"
ACTUAL_LEAF_HASH="$(extract_binary_leaf_hash "${TMP_OUT}")"
if ! printf '%s\n' "${ACTUAL_DR}" | grep -Fq "identifier \"${IDENT}\"" \
    || [[ "${ACTUAL_LEAF_HASH}" != "${EXPECTED_HASH}" ]]; then
    echo "错误：签名后校验未命中期望证书 leaf hash (${EXPECTED_HASH}，实际: ${ACTUAL_LEAF_HASH:-<empty>})，拒绝覆盖 ${OUT}！" >&2
    echo "实际输出：${ACTUAL_DR}" >&2
    exit 1
fi

# 原子替换，避免直接覆盖正在运行的可执行文件引发 macOS Code Signature Invalid SIGKILL
mv -f "${TMP_OUT}" "${OUT}"

echo "==> 签名校验 (Designated Requirement):"
printf '%s\n' "${ACTUAL_DR}" | grep 'designated =>' || true
echo "==> 编译与签名成功：${OUT}"

PLIST="${REAL_HOME}/Library/LaunchAgents/${IDENT}.plist"
UID_NUM="$(id -u)"
if [[ "${GEMINI_ALLOW_NO_RELOAD:-0}" != "1" ]] \
    && [[ "${OUT}" == "${REAL_HOME}/.local/bin/gemini-allow" ]] \
    && [[ -f "${PLIST}" ]]; then
    echo "==> 正在刷新 LaunchAgent (${IDENT}) 以更新 macOS LWCR 签名缓存..."
    if launchctl print "gui/${UID_NUM}/${IDENT}" >/dev/null 2>&1; then
        launchctl bootout "gui/${UID_NUM}/${IDENT}" 2>/dev/null || true
        for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20 21 22 23 24 25; do
            launchctl print "gui/${UID_NUM}/${IDENT}" >/dev/null 2>&1 || break
            sleep 0.2
        done
    fi
    launchctl enable "gui/${UID_NUM}/${IDENT}" 2>/dev/null || true

    BOOTSTRAPPED=0
    for _ in 1 2 3 4 5; do
        if launchctl bootstrap "gui/${UID_NUM}" "${PLIST}" 2>/dev/null; then
            BOOTSTRAPPED=1
            break
        fi
        if launchctl print "gui/${UID_NUM}/${IDENT}" >/dev/null 2>&1; then
            BOOTSTRAPPED=1
            break
        fi
        sleep 0.4
    done
    if [[ "${BOOTSTRAPPED}" != "1" ]]; then
        echo "错误：launchctl bootstrap 失败，${IDENT} 未能重新加载（请检查 ${PLIST}）。" >&2
        exit 1
    fi

    for _ in 1 2 3 4 5 6 7 8 9 10; do
        pgrep -x gemini-allow >/dev/null 2>&1 && break
        sleep 0.2
    done
    if ! pgrep -x gemini-allow >/dev/null 2>&1; then
        launchctl kickstart "gui/${UID_NUM}/${IDENT}" 2>/dev/null || true
        sleep 0.5
    fi

    if ! pgrep -x gemini-allow >/dev/null 2>&1 \
        && ! launchctl print "gui/${UID_NUM}/${IDENT}" 2>/dev/null | grep -q "state = running"; then
        echo "错误：${IDENT} 重新加载后未进入运行状态。" >&2
        exit 1
    fi
fi

QUEUE_CFG="${REAL_HOME}/.local/state/gemini-dispatch/queue-config.json"
QUEUE_CLI="${REAL_HOME}/.local/bin/gemini-dispatch-queue"
if [[ -f "${QUEUE_CFG}" ]] && grep -Eq '"allow_cua_fallback"[[:space:]]*:[[:space:]]*true' "${QUEUE_CFG}" 2>/dev/null; then
    if [[ "${GEMINI_ALLOW_LOCK_PURE_AX:-0}" == "1" ]] && [[ -x "${QUEUE_CLI}" ]]; then
        echo "==> 正在清除 queue-config.json 中的 allow_cua_fallback 以锁定 100% 纯 native-ax 零弹窗模式..."
        "${QUEUE_CLI}" config --clear-allow-cua-fallback >/dev/null || true
    else
        echo "==> 提示：检测到 ${QUEUE_CFG} 中仍开启 \"allow_cua_fallback\": true。"
        echo "    新版 gemini-allow 已原生支持 Gemini 1.156.8+ ConnectedFolderNSMenu 搜索框挂载、Remove <name> 与 All files & folders；"
        echo "    可执行以下命令关闭 cua 回退、彻底锁定 100% 纯 native-ax 零弹窗模式："
        echo "    ${QUEUE_CLI} config --clear-allow-cua-fallback   # 或: ${QUEUE_CLI} config --allow-cua-fallback off"
    fi
fi
