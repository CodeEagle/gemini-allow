#!/usr/bin/env bash
set -euo pipefail

# setup-cert.sh: 导入（或按需导出同步）仓库内置的固定本地代码签名证书 (.p12)
#
# 安全红线：
# 1. 彻底废除运行时 openssl req -newkey 动态生成逻辑，杜绝多证书漂移导致 macOS TCC 辅助功能掉权。
# 2. 绝不写入或解锁 ~/.local/share/gemini-allow-sign（保护宿主机已锁定的持久身份）。
# 3. 仅在目标 KEYCHAIN 尚无该签名身份且当前环境对钥匙串具备写权限时导入 config/gemini-allow-local-code-sign.p12。
# 4. 支持 --export-current [输出.p12] 供宿主机按需将当前钥匙串中的持久签名身份导出同步至仓库。

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SIGN_ID="gemini-allow-local-code-sign"

REAL_HOME="$(dscl . -read "/Users/$(id -un)" NFSHomeDirectory 2>/dev/null | awk '{print $2}' || true)"
if [[ -z "${REAL_HOME}" && "${HOME}" == *"/.gemini/users/"* ]]; then
    REAL_HOME="${HOME%%/.gemini/users/*}"
fi
REAL_HOME="${REAL_HOME:-${HOME}}"

KEYCHAIN="${KEYCHAIN:-${REAL_HOME}/Library/Keychains/login.keychain-db}"
P12_PATH="${GEMINI_ALLOW_P12_PATH:-${ROOT_DIR}/config/gemini-allow-local-code-sign.p12}"
SHA1_PATH="${GEMINI_ALLOW_SHA1_PATH:-${ROOT_DIR}/config/gemini-allow-local-code-sign.sha1}"
P12_PASS="${GEMINI_ALLOW_P12_PASS:-gemini-allow}"

usage() {
    cat <<EOF
用法:
  bash ${ROOT_DIR}/scripts/setup-cert.sh
      若目标钥匙串 (${KEYCHAIN}) 尚无代码签名身份 '${SIGN_ID}'，则导入仓库内置固定证书包：
      ${P12_PATH}

  bash ${ROOT_DIR}/scripts/setup-cert.sh --export-current [目标.p12]
      在宿主机终端将当前钥匙串中的 '${SIGN_ID}' 持久签名身份（证书 + 私钥）导出为固定 .p12，
      并同步更新对应的 .sha1 指纹文件。
EOF
}

normalize_sha1() {
    printf '%s' "${1:-}" | tr -d ' :	\r\n' | tr 'a-f' 'A-F'
}

is_in_seatbelt_default_keychain() {
    if [[ "${HOME}" != "${REAL_HOME}" && "${HOME}" == *"/.gemini/users/"* && "${KEYCHAIN}" == "${REAL_HOME}/Library/Keychains/"* ]]; then
        return 0
    fi
    return 1
}

export_current_identity() {
    local target_p12="${1:-${P12_PATH}}"
    local target_sha1="${target_p12%.p12}.sha1"

    if is_in_seatbelt_default_keychain; then
        echo "错误：当前处于受限沙盒环境，无法访问宿主机登录钥匙串导出私钥 (${KEYCHAIN})。" >&2
        echo "请在宿主机终端执行：bash ${ROOT_DIR}/scripts/setup-cert.sh --export-current" >&2
        exit 1
    fi
    if [[ ! -f "${KEYCHAIN}" || ! -r "${KEYCHAIN}" ]]; then
        echo "错误：找不到或无法读取目标钥匙串文件：${KEYCHAIN}" >&2
        exit 1
    fi

    local id_listing=""
    id_listing="$(security find-identity -p codesigning "${KEYCHAIN}" 2>/dev/null || true)"
    if ! printf '%s\n' "${id_listing}" | grep -Fq "\"${SIGN_ID}\""; then
        echo "错误：在钥匙串 (${KEYCHAIN}) 中未找到代码签名身份 '${SIGN_ID}'，无法导出。" >&2
        exit 1
    fi

    local tmp_dir=""
    tmp_dir="$(mktemp -d /tmp/gemini-allow-export.XXXXXX)"
    trap 'rm -rf "${tmp_dir}"' RETURN

    local raw_p12="${tmp_dir}/all_identities.p12"
    echo "==> 正在从钥匙串 (${KEYCHAIN}) 导出代码签名身份 '${SIGN_ID}'（可能弹出系统钥匙串授权提示）..."
    if ! security export -k "${KEYCHAIN}" -t identities -f pkcs12 -P "${P12_PASS}" -o "${raw_p12}" >/dev/null 2>&1; then
        echo "错误：security export 导出失败（私钥可能被标记为不可导出，或当前会话无 GUI 钥匙串授权权限）。" >&2
        exit 1
    fi

    local exported_hash=""
    exported_hash="$(openssl pkcs12 -in "${raw_p12}" -passin "pass:${P12_PASS}" -nokeys 2>/dev/null \
        | openssl x509 -noout -fingerprint -sha1 2>/dev/null \
        | sed 's/^.*=//; s/://g' | tr 'a-f' 'A-F' || true)"
    exported_hash="$(normalize_sha1 "${exported_hash}")"
    if [[ ! "${exported_hash}" =~ ^[0-9A-F]{40}$ ]]; then
        echo "错误：无法从导出的 PKCS#12 包解析有效的 40 位 SHA-1 证书指纹。" >&2
        exit 1
    fi

    mkdir -p "$(dirname "${target_p12}")"
    mv -f "${raw_p12}" "${target_p12}"
    chmod 644 "${target_p12}"
    printf '%s\n' "${exported_hash}" > "${target_sha1}"
    echo "==> 导出完成：${target_p12}"
    echo "==> 证书 SHA-1 指纹：${exported_hash} (已写入 ${target_sha1})"
}

if [[ "${1:-}" == "--help" || "${1:-}" == "-h" ]]; then
    usage
    exit 0
fi

if [[ "${1:-}" == "--export-current" ]]; then
    shift
    export_current_identity "${1:-${P12_PATH}}"
    exit 0
fi

if [[ "${#}" -gt 0 ]]; then
    echo "错误：未知参数 '${1}'。" >&2
    usage >&2
    exit 2
fi

BUNDLED_HASH=""
if [[ -r "${SHA1_PATH}" ]]; then
    BUNDLED_HASH="$(normalize_sha1 "$(cat "${SHA1_PATH}")")"
fi

if is_in_seatbelt_default_keychain; then
    echo "错误：当前处于受限沙盒环境，无法向宿主机登录钥匙串 (${KEYCHAIN}) 写入代码签名证书。" >&2
    echo "请在宿主机终端执行：bash ${ROOT_DIR}/scripts/build.sh" >&2
    exit 1
fi

if [[ ! -f "${KEYCHAIN}" ]]; then
    echo "错误：目标钥匙串不存在：${KEYCHAIN}" >&2
    exit 1
fi

ID_OUT="$(security find-identity -p codesigning "${KEYCHAIN}" 2>/dev/null || true)"
if [[ -n "${BUNDLED_HASH}" ]] && printf '%s\n' "${ID_OUT}" | tr 'a-f' 'A-F' | grep -Fq "${BUNDLED_HASH}"; then
    echo "==> 固定代码签名身份 (${BUNDLED_HASH}) 已存在于钥匙串 (${KEYCHAIN})，跳过导入。"
    exit 0
fi
if printf '%s\n' "${ID_OUT}" | grep -Fq "\"${SIGN_ID}\""; then
    EXISTING_HASH="$(printf '%s\n' "${ID_OUT}" | grep -F "\"${SIGN_ID}\"" | grep -Eo '[0-9A-Fa-f]{40}' | head -n 1 | tr 'a-f' 'A-F' || true)"
    echo "==> 代码签名身份 '${SIGN_ID}' (${EXISTING_HASH:-existing}) 已存在于钥匙串 (${KEYCHAIN})，保留现有身份不覆盖。"
    exit 0
fi

if [[ ! -w "${KEYCHAIN}" ]]; then
    echo "错误：目标钥匙串不可写，无法导入代码签名证书：${KEYCHAIN}" >&2
    exit 1
fi

if [[ ! -r "${P12_PATH}" ]]; then
    echo "错误：找不到仓库内置固定证书包：${P12_PATH}" >&2
    exit 1
fi

echo "==> 正在将仓库内置固定代码签名证书 (${P12_PATH}) 导入钥匙串 (${KEYCHAIN})..."
if ! security import "${P12_PATH}" -k "${KEYCHAIN}" -P "${P12_PASS}" -T /usr/bin/codesign >/dev/null 2>&1; then
    echo "错误：security import 导入固定代码签名证书失败（当前环境可能处于无钥匙串写权限的沙盒中）。" >&2
    exit 1
fi

VERIFY_OUT="$(security find-identity -p codesigning "${KEYCHAIN}" 2>/dev/null || true)"
if ! printf '%s\n' "${VERIFY_OUT}" | grep -Fq "\"${SIGN_ID}\""; then
    echo "错误：导入后在钥匙串 (${KEYCHAIN}) 中仍未检测到代码签名身份 '${SIGN_ID}'。" >&2
    exit 1
fi

echo "==> 固定代码签名证书 '${SIGN_ID}' (${BUNDLED_HASH:-imported}) 导入完成！"
