<?php
/**
 * Razorpay Cross-Domain Payment Bridge for Quotation Studio Pro
 * Upload this file to: https://onlineclothier.infinityfreeapp.com/verify_pament_1.php
 */

declare(strict_types=1);

$BRIDGE_CFG = [
    'bridge_secret'       => '3b4d6f0d7e9a4c1f8b2e5a6d9c0f1e2a3b4c5d6e7f8a9b0c1d2e3f4a5b6c7d8',
    'razorpay_key_id'     => 'rzp_live_SzziyLkZVWSPYh',
    // Required for UPI Intent/QR on live checkout: paste your Razorpay Live Key Secret here (or set RAZORPAY_KEY_SECRET env var).
    'razorpay_key_secret' => '',
    'default_return_url'  => 'http://127.0.0.1:5000/',
];

function getBridgeSecret(): string {
    global $BRIDGE_CFG;
    return (string) ($BRIDGE_CFG['bridge_secret'] ?? '');
}

function getRazorpayKeyId(): string {
    global $BRIDGE_CFG;
    return (string) ($BRIDGE_CFG['razorpay_key_id'] ?? '');
}

function getRazorpayKeySecret(): string {
    global $BRIDGE_CFG;
    $env = getenv('RAZORPAY_KEY_SECRET');
    if (is_string($env) && trim($env) !== '') {
        return trim($env);
    }
    return trim((string) ($BRIDGE_CFG['razorpay_key_secret'] ?? ''));
}

function getDefaultReturnUrl(): string {
    global $BRIDGE_CFG;
    return (string) ($BRIDGE_CFG['default_return_url'] ?? 'http://127.0.0.1:5000/');
}

function hasRazorpaySecret(): bool {
    $sec = getRazorpayKeySecret();
    return $sec !== ''
        && $sec !== 'PASTE_YOUR_RAZORPAY_KEY_SECRET_HERE'
        && $sec !== getBridgeSecret();
}

function h(string $val): string {
    return htmlspecialchars($val, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8');
}

function signHmac(string $data): string {
    return hash_hmac('sha256', $data, getBridgeSecret());
}

function safeReturnUrl(string $candidate): string {
    $fallback = getDefaultReturnUrl();
    if ($candidate === '') {
        return $fallback;
    }
    $parts = parse_url($candidate);
    if (!is_array($parts) || empty($parts['scheme']) || empty($parts['host'])) {
        return $fallback;
    }
    $scheme  = strtolower((string) $parts['scheme']);
    $host    = strtolower((string) $parts['host']);
    $allowed = ['127.0.0.1', 'localhost', 'onlineclothier.infinityfreeapp.com'];
    $isRender = ($scheme === 'https' && substr($host, -13) === '.onrender.com');
    if ($isRender || (in_array($scheme, ['http', 'https'], true) && in_array($host, $allowed, true))) {
        return $candidate;
    }
    return $fallback;
}

function buildReturnRedirect(
    string $returnUrl,
    string $status,
    string $txRef,
    string $amountPaise,
    string $currency,
    string $qno,
    string $paymentId = '',
    string $orderId = '',
    string $error = ''
): string {
    $ts  = (string) time();
    $sig = signHmac("$status|$txRef|$amountPaise|$currency|$qno|$paymentId|$orderId|$ts");
    $qs  = http_build_query([
        'rzp_bridge'   => '1',
        'status'       => $status,
        'tx_ref'       => $txRef,
        'amount_paise' => $amountPaise,
        'currency'     => $currency,
        'qno'          => $qno,
        'payment_id'   => $paymentId,
        'order_id'     => $orderId,
        'ts'           => $ts,
        'bridge_sig'   => $sig,
        'error'        => $error,
    ]);
    $sep = (strpos($returnUrl, '?') === false) ? '?' : '&';
    return $returnUrl . $sep . $qs;
}

function redirectBack(string $url): void {
    header('Location: ' . $url, true, 302);
    $jsonUrl = json_encode($url, JSON_HEX_TAG | JSON_HEX_APOS | JSON_HEX_QUOT | JSON_HEX_AMP);
    echo '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">';
    echo '<title>Redirecting...</title>';
    echo '<style>*{box-sizing:border-box}body{font-family:Inter,Arial,sans-serif;background:#0f172a;color:#f8fafc;min-height:100vh;min-height:100dvh;margin:0;padding:20px;display:flex;align-items:center;justify-content:center;text-align:center}';
    echo '.box{max-width:420px;width:100%;background:#1e293b;border:1px solid #334155;border-radius:16px;padding:24px 20px}p{margin:0;font-size:14px;line-height:1.5;color:#cbd5e1}a{color:#60a5fa;font-weight:600}</style>';
    echo '</head><body><div class="box"><p>Returning to Quotation Studio... <a href="' . h($url) . '">Click here if not redirected</a>.</p></div>';
    echo '<script>window.location.replace(' . ($jsonUrl !== false ? $jsonUrl : '""') . ');</script></body></html>';
    exit;
}

function createRazorpayOrder(int $amountPaise, string $currency, string $txRef, string $qno): array {
    if (!function_exists('curl_init')) {
        return ['ok' => false, 'error' => 'PHP cURL extension is not enabled on this server.'];
    }
    $ch = curl_init('https://api.razorpay.com/v1/orders');
    if ($ch === false) {
        return ['ok' => false, 'error' => 'Could not initialize cURL for Razorpay API.'];
    }
    $body = json_encode([
        'amount'   => $amountPaise,
        'currency' => $currency,
        'receipt'  => $txRef,
        'notes'    => ['quotation_no' => $qno, 'tx_ref' => $txRef],
    ]);
    curl_setopt_array($ch, [
        CURLOPT_RETURNTRANSFER => true,
        CURLOPT_POST           => true,
        CURLOPT_POSTFIELDS     => $body !== false ? $body : '{}',
        CURLOPT_USERPWD        => getRazorpayKeyId() . ':' . getRazorpayKeySecret(),
        CURLOPT_HTTPHEADER     => ['Content-Type: application/json'],
        CURLOPT_TIMEOUT        => 20,
    ]);
    $raw  = curl_exec($ch);
    $code = (int) curl_getinfo($ch, CURLINFO_HTTP_CODE);
    $err  = curl_error($ch);
    curl_close($ch);

    if (!is_string($raw)) {
        return ['ok' => false, 'error' => 'Razorpay API cURL error: ' . $err];
    }
    $decoded = json_decode($raw, true);
    if ($code < 200 || $code >= 300 || !is_array($decoded) || empty($decoded['id'])) {
        $msg = (is_array($decoded) && isset($decoded['error']['description']))
            ? (string) $decoded['error']['description']
            : "Razorpay Orders API failed (HTTP $code)";
        return ['ok' => false, 'error' => $msg];
    }
    return ['ok' => true, 'order_id' => (string) $decoded['id']];
}

function renderMessagePage(string $title, string $message, string $backUrl = ''): void {
    http_response_code(400);
    echo '<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">';
    echo '<title>' . h($title) . '</title>';
    echo '<style>*{box-sizing:border-box}body{font-family:Inter,Arial,sans-serif;background:linear-gradient(135deg,#0f172a,#1e293b);color:#0f172a;display:flex;align-items:flex-start;justify-content:center;min-height:100vh;min-height:100dvh;margin:0;padding:clamp(12px,3vw,24px);overflow-y:auto}';
    echo '.card{max-width:460px;width:100%;margin:auto;background:#fff;border-radius:16px;padding:clamp(20px,4vw,28px);box-shadow:0 24px 60px rgba(0,0,0,.4)}';
    echo 'h1{margin:0 0 10px;font-size:clamp(18px,4.5vw,21px);line-height:1.3;overflow-wrap:anywhere}p{margin:0;color:#475569;font-size:14px;line-height:1.55;overflow-wrap:anywhere}';
    echo '.btn{display:inline-flex;align-items:center;justify-content:center;min-height:44px;margin-top:18px;background:#2563eb;color:#fff;text-decoration:none;padding:10px 18px;border-radius:10px;font-weight:600;font-size:14px;text-align:center}';
    echo '.btn:hover{background:#1d4ed8}@media (max-width:480px){.btn{width:100%}}</style>';
    echo '</head><body><div class="card"><h1>' . h($title) . '</h1><p>' . h($message) . '</p>';
    if ($backUrl !== '') {
        echo '<a class="btn" href="' . h($backUrl) . '">← Return to Quotation Studio</a>';
    }
    echo '</div></body></html>';
    exit;
}

$req  = !empty($_POST) ? $_POST : $_GET;
$step = (string) ($req['step'] ?? 'initiate');

/* =========================================================
   STEP 2: HANDLE CHECKOUT COMPLETION OR CANCELLATION
========================================================= */
if ($_SERVER['REQUEST_METHOD'] === 'POST' && ($step === 'complete' || $step === 'cancel')) {
    $txRef       = (string) ($_POST['tx_ref'] ?? '');
    $amountPaise = (string) ($_POST['amount_paise'] ?? '');
    $currency    = (string) ($_POST['currency'] ?? 'INR');
    $qno         = (string) ($_POST['qno'] ?? '');
    $returnUrl   = safeReturnUrl((string) ($_POST['return_url'] ?? ''));
    $orderId     = (string) ($_POST['order_id'] ?? '');
    $ts          = (string) ($_POST['ts'] ?? '');
    $checkoutSig = (string) ($_POST['checkout_sig'] ?? '');

    $expectedCheckoutSig = signHmac("checkout|$txRef|$amountPaise|$currency|$qno|$returnUrl|$orderId|$ts");
    if ($checkoutSig === '' || !hash_equals($expectedCheckoutSig, $checkoutSig)) {
        renderMessagePage('Invalid Checkout Session', 'Checkout integrity verification failed.', $returnUrl);
    }

    if ($step === 'cancel') {
        redirectBack(buildReturnRedirect($returnUrl, 'cancelled', $txRef, $amountPaise, $currency, $qno, '', $orderId, 'Payment was cancelled by user.'));
    }

    $rzpPaymentId = (string) ($_POST['razorpay_payment_id'] ?? '');
    $rzpOrderId   = (string) ($_POST['razorpay_order_id'] ?? '');
    $rzpSignature = (string) ($_POST['razorpay_signature'] ?? '');

    if ($orderId !== '' && hasRazorpaySecret()) {
        if ($rzpPaymentId === '' || $rzpOrderId !== $orderId || $rzpSignature === '') {
            redirectBack(buildReturnRedirect($returnUrl, 'failed', $txRef, $amountPaise, $currency, $qno, $rzpPaymentId, $orderId, 'Missing Razorpay payment confirmation fields.'));
        }
        $expectedRzpSig = hash_hmac('sha256', $rzpOrderId . '|' . $rzpPaymentId, getRazorpayKeySecret());
        if (!hash_equals($expectedRzpSig, $rzpSignature)) {
            redirectBack(buildReturnRedirect($returnUrl, 'failed', $txRef, $amountPaise, $currency, $qno, $rzpPaymentId, $orderId, 'Razorpay signature verification failed.'));
        }
    } else {
        if (preg_match('/^pay_[A-Za-z0-9]+$/', $rzpPaymentId) !== 1) {
            redirectBack(buildReturnRedirect($returnUrl, 'failed', $txRef, $amountPaise, $currency, $qno, $rzpPaymentId, $orderId, 'Invalid or missing Razorpay Payment ID.'));
        }
    }

    redirectBack(buildReturnRedirect($returnUrl, 'paid', $txRef, $amountPaise, $currency, $qno, $rzpPaymentId, $rzpOrderId));
}

/* =========================================================
   STEP 1: VERIFY SIGNED BRIDGE REQUEST & OPEN RAZORPAY
========================================================= */
$txRef         = (string) ($req['tx_ref'] ?? '');
$amountPaise   = (string) ($req['amount_paise'] ?? '');
$currency      = strtoupper((string) ($req['currency'] ?? 'INR'));
$qno           = (string) ($req['qno'] ?? 'QUO');
$customerName  = (string) ($req['customer_name'] ?? '');
$customerEmail = (string) ($req['customer_email'] ?? '');
$customerPhone = (string) ($req['customer_phone'] ?? '');
$returnUrl     = safeReturnUrl((string) ($req['return_url'] ?? ''));
$ts            = (string) ($req['ts'] ?? '');
$bridgeSig     = (string) ($req['bridge_sig'] ?? '');

if ($txRef === '' && $amountPaise === '' && $bridgeSig === '') {
    renderMessagePage(
        'Razorpay Payment Bridge Active',
        'This endpoint accepts signed payment requests from Quotation Studio Pro and redirects back after Razorpay verification.',
        getDefaultReturnUrl()
    );
}

if ($txRef === '' || $amountPaise === '' || $ts === '' || $bridgeSig === '') {
    renderMessagePage('Invalid Payment Request', 'Missing required payment bridge parameters.', $returnUrl);
}
if (abs(time() - (int) $ts) > 900) {
    renderMessagePage('Expired Request', 'This payment initiation request has expired. Please try again from Quotation Studio.', $returnUrl);
}

$expectedBridgeSig = signHmac("$txRef|$amountPaise|$currency|$qno|$returnUrl|$ts");
if (!hash_equals($expectedBridgeSig, $bridgeSig)) {
    renderMessagePage('Unauthorized Request', 'Bridge HMAC signature verification failed.', $returnUrl);
}

$amountInt = (int) $amountPaise;
if ($amountInt < 100) {
    redirectBack(buildReturnRedirect($returnUrl, 'failed', $txRef, $amountPaise, $currency, $qno, '', '', 'Minimum payable amount is 1.00.'));
}

$orderId = '';
if (hasRazorpaySecret()) {
    $orderRes = createRazorpayOrder($amountInt, $currency, $txRef, $qno);
    if (!$orderRes['ok']) {
        redirectBack(buildReturnRedirect($returnUrl, 'failed', $txRef, $amountPaise, $currency, $qno, '', '', (string) $orderRes['error']));
    }
    $orderId = (string) $orderRes['order_id'];
}

$checkoutTs  = (string) time();
$checkoutSig = signHmac("checkout|$txRef|$amountPaise|$currency|$qno|$returnUrl|$orderId|$checkoutTs");
$displayAmt  = number_format($amountInt / 100, 2);

$rzpPayload = [
    'key'         => getRazorpayKeyId(),
    'amount'      => $amountInt,
    'currency'    => $currency,
    'name'        => 'Quotation Studio Pro',
    'description' => 'Payment ' . $qno . ' (' . $txRef . ')',
    'prefill'     => [
        'name'    => $customerName,
        'email'   => $customerEmail,
        'contact' => $customerPhone,
    ],
    'config'      => [
        'display' => [
            'blocks' => [
                'upi_block' => [
                    'name'        => 'Pay via UPI / QR',
                    'instruments' => [['method' => 'upi']],
                ],
            ],
            'sequence'    => ['block.upi_block'],
            'preferences' => ['show_default_blocks' => true],
        ],
    ],
];
if ($orderId !== '') {
    $rzpPayload['order_id'] = $orderId;
}
$rzpJson = json_encode($rzpPayload, JSON_UNESCAPED_SLASHES);
if ($rzpJson === false) {
    $rzpJson = '{}';
}
?>
<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Razorpay Secure Checkout — <?php echo h($qno); ?></title>
<style>
  *{box-sizing:border-box;margin:0;padding:0}
  html,body{min-height:100%}
  body{
    font-family:Inter,system-ui,-apple-system,Arial,sans-serif;
    background:linear-gradient(135deg,#0f172a,#1e293b);
    min-height:100vh;
    min-height:100dvh;
    display:flex;
    align-items:flex-start;
    justify-content:center;
    padding:clamp(12px,3vw,24px);
    overflow-y:auto;
    -webkit-overflow-scrolling:touch;
    color:#0f172a;
  }
  .pay-card{
    width:100%;
    max-width:460px;
    margin:auto;
    background:#fff;
    border-radius:18px;
    overflow:hidden;
    box-shadow:0 28px 65px rgba(0,0,0,.45);
  }
  .pay-head{background:#0f172a;color:#fff;padding:22px 24px}
  .pay-head h1{font-size:clamp(17px,4vw,20px);font-weight:700;line-height:1.3}
  .pay-head p{font-size:12.5px;color:#94a3b8;margin-top:5px;overflow-wrap:anywhere}
  .pay-body{padding:24px}
  .row{
    display:flex;
    justify-content:space-between;
    align-items:flex-start;
    gap:12px;
    padding:10px 0;
    border-bottom:1px solid #f1f5f9;
    font-size:13.5px;
  }
  .row span{color:#64748b;flex-shrink:0}
  .row strong{
    color:#0f172a;
    text-align:right;
    overflow-wrap:anywhere;
    word-break:break-word;
    min-width:0;
  }
  .amt-box{
    margin:16px 0;
    background:#f8fafc;
    border:1px solid #e2e8f0;
    border-radius:12px;
    padding:14px 12px;
    text-align:center;
  }
  .amt-box small{display:block;color:#64748b;font-size:12px;margin-bottom:4px}
  .amt-box strong{
    display:block;
    font-size:clamp(22px,6vw,28px);
    line-height:1.2;
    color:#0f172a;
    overflow-wrap:anywhere;
  }
  .btn{
    width:100%;
    min-height:46px;
    padding:12px 16px;
    border:0;
    border-radius:10px;
    font-size:14.5px;
    font-weight:700;
    cursor:pointer;
    margin-top:8px;
    touch-action:manipulation;
    transition:background .15s,transform .08s,opacity .15s;
  }
  .btn:active{transform:scale(.99)}
  .btn-pay{background:#2563eb;color:#fff}
  .btn-pay:hover{background:#1d4ed8}
  .btn-cancel{background:#f1f5f9;color:#334155}
  .btn-cancel:hover{background:#e2e8f0}
  @media (max-width:480px){
    .pay-card{border-radius:14px}
    .pay-head{padding:18px 16px}
    .pay-body{padding:18px 16px}
    .row{font-size:13px;padding:9px 0}
  }
  @media (max-width:360px){
    .row{flex-direction:column;gap:3px}
    .row strong{text-align:left}
  }
</style>
</head>
<body>
  <div class="pay-card">
    <div class="pay-head">
      <h1>Complete Quotation Payment</h1>
      <p>Verified merchant checkout · onlineclothier.infinityfreeapp.com</p>
    </div>
    <div class="pay-body">
      <div class="row"><span>Reference / Plan</span><strong>#<?php echo h($qno); ?></strong></div>
      <div class="row"><span>Reference ID</span><strong><?php echo h($txRef); ?></strong></div>
      <?php if ($customerName !== ''): ?>
        <div class="row"><span>Customer</span><strong><?php echo h($customerName); ?></strong></div>
      <?php endif; ?>
      <div class="amt-box">
        <small>Payable Amount (<?php echo h($currency); ?>)</small>
        <strong><?php echo h($currency); ?> <?php echo h($displayAmt); ?></strong>
      </div>
      <button type="button" class="btn btn-pay" id="payNowBtn">Pay Now via Razorpay</button>
      <button type="button" class="btn btn-cancel" id="cancelPayBtn">Cancel &amp; Return</button>
    </div>
  </div>

  <form id="completeForm" method="POST" action="" data-rzp="<?php echo h($rzpJson); ?>">
    <input type="hidden" name="step" id="fStep" value="complete">
    <input type="hidden" name="tx_ref" value="<?php echo h($txRef); ?>">
    <input type="hidden" name="amount_paise" value="<?php echo h($amountPaise); ?>">
    <input type="hidden" name="currency" value="<?php echo h($currency); ?>">
    <input type="hidden" name="qno" value="<?php echo h($qno); ?>">
    <input type="hidden" name="return_url" value="<?php echo h($returnUrl); ?>">
    <input type="hidden" name="order_id" value="<?php echo h($orderId); ?>">
    <input type="hidden" name="ts" value="<?php echo h($checkoutTs); ?>">
    <input type="hidden" name="checkout_sig" value="<?php echo h($checkoutSig); ?>">
    <input type="hidden" name="razorpay_payment_id" id="fPaymentId">
    <input type="hidden" name="razorpay_order_id" id="fOrderId">
    <input type="hidden" name="razorpay_signature" id="fSignature">
  </form>

  <script src="https://checkout.razorpay.com/v1/checkout.js"></script>
  <script>
    (function () {
      var form = document.getElementById('completeForm');
      var cfg = JSON.parse(form.getAttribute('data-rzp') || '{}');
      var submitting = false;

      function submitCancel() {
        if (submitting) return;
        submitting = true;
        document.getElementById('fStep').value = 'cancel';
        form.submit();
      }

      function openCheckout() {
        if (typeof window.Razorpay !== 'function') {
          alert('Razorpay Checkout failed to load. Please check your internet connection.');
          return;
        }
        var options = {
          key: cfg.key,
          amount: cfg.amount,
          currency: cfg.currency,
          name: cfg.name,
          description: cfg.description,
          prefill: cfg.prefill || {},
          theme: { color: '#2563eb' },
          config: cfg.config || undefined,
          handler: function (resp) {
            submitting = true;
            document.getElementById('fStep').value = 'complete';
            document.getElementById('fPaymentId').value = resp.razorpay_payment_id || '';
            document.getElementById('fOrderId').value = resp.razorpay_order_id || '';
            document.getElementById('fSignature').value = resp.razorpay_signature || '';
            form.submit();
          },
          modal: {
            ondismiss: submitCancel
          }
        };
        if (cfg.order_id) {
          options.order_id = cfg.order_id;
        }
        var rzp = new window.Razorpay(options);
        if (typeof rzp.on === 'function') {
          rzp.on('payment.failed', function (ev) {
            var reason = (ev && ev.error && (ev.error.description || ev.error.reason)) || 'Payment failed. Please try another method.';
            alert(reason);
          });
        }
        rzp.open();
      }

      document.getElementById('payNowBtn').onclick = openCheckout;
      document.getElementById('cancelPayBtn').onclick = submitCancel;
      window.addEventListener('load', openCheckout);
    })();
  </script>
</body>
</html>
