package com.gpuledger.dashboard;

import android.app.Activity;
import android.content.Intent;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.os.SystemClock;
import android.webkit.CookieManager;
import android.webkit.SslErrorHandler;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.net.http.SslCertificate;
import android.net.http.SslError;
import android.widget.Toast;

import java.io.ByteArrayInputStream;
import java.io.InputStream;
import java.security.cert.CertificateFactory;
import java.security.cert.X509Certificate;
import java.util.Collection;
import java.util.List;

public final class MainActivity extends Activity {
    private static final String HOST = "192.0.2.10";
    private static final int PORT = 8760;
    private static final String START_URL = "https://" + HOST + ":" + PORT + "/";

    private WebView webView;
    private long lastBackPress;
    private X509Certificate trustedCa;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        getWindow().setStatusBarColor(Color.rgb(18, 59, 54));
        getWindow().setNavigationBarColor(Color.rgb(18, 59, 54));

        webView = new WebView(this);
        webView.setBackgroundColor(Color.rgb(244, 248, 245));
        WebView.setWebContentsDebuggingEnabled(false);
        setContentView(webView);

        WebSettings settings = webView.getSettings();
        settings.setJavaScriptEnabled(true);
        settings.setDomStorageEnabled(true);
        settings.setAllowFileAccess(false);
        settings.setAllowContentAccess(false);
        settings.setUseWideViewPort(true);
        settings.setLoadWithOverviewMode(false);
        settings.setTextZoom(100);
        settings.setMixedContentMode(WebSettings.MIXED_CONTENT_NEVER_ALLOW);
        settings.setUserAgentString(settings.getUserAgentString() + " GPU-Ledger-Android/1.0");

        CookieManager cookies = CookieManager.getInstance();
        cookies.setAcceptCookie(true);
        cookies.setAcceptThirdPartyCookies(webView, false);

        webView.setWebChromeClient(new WebChromeClient());
        webView.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, String url) {
                Uri uri = Uri.parse(url);
                if ("https".equals(uri.getScheme()) && HOST.equals(uri.getHost()) && uri.getPort() == PORT) {
                    return false;
                }
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, uri));
                } catch (Exception ignored) {
                    Toast.makeText(MainActivity.this, "无法打开外部链接", Toast.LENGTH_SHORT).show();
                }
                return true;
            }

            @Override
            public void onReceivedSslError(WebView view, SslErrorHandler handler, SslError error) {
                if (error.getPrimaryError() == SslError.SSL_UNTRUSTED && isExpectedCertificate(error)) {
                    handler.proceed();
                    return;
                }
                handler.cancel();
                Toast.makeText(MainActivity.this, "无法安全连接 GPU 台账", Toast.LENGTH_LONG).show();
            }
        });

        if (savedInstanceState == null) {
            webView.loadUrl(START_URL);
        } else {
            webView.restoreState(savedInstanceState);
        }
    }

    private X509Certificate loadTrustedCa() {
        if (trustedCa != null) {
            return trustedCa;
        }
        try (InputStream stream = getAssets().open("gpu-ledger-ca.cer")) {
            CertificateFactory factory = CertificateFactory.getInstance("X.509");
            trustedCa = (X509Certificate) factory.generateCertificate(stream);
            return trustedCa;
        } catch (Exception exception) {
            return null;
        }
    }

    private boolean isExpectedCertificate(SslError error) {
        Uri url = Uri.parse(error.getUrl());
        if (!"https".equals(url.getScheme()) || !HOST.equals(url.getHost()) || url.getPort() != PORT) {
            return false;
        }
        try {
            SslCertificate displayed = error.getCertificate();
            Bundle state = SslCertificate.saveState(displayed);
            byte[] encoded = state.getByteArray("x509-certificate");
            if (encoded == null) {
                return false;
            }
            CertificateFactory factory = CertificateFactory.getInstance("X.509");
            X509Certificate leaf = (X509Certificate) factory.generateCertificate(
                    new ByteArrayInputStream(encoded));
            X509Certificate ca = loadTrustedCa();
            if (ca == null || !leaf.getIssuerX500Principal().equals(ca.getSubjectX500Principal())) {
                return false;
            }
            leaf.checkValidity();
            leaf.verify(ca.getPublicKey());

            Collection<List<?>> names = leaf.getSubjectAlternativeNames();
            if (names == null) {
                return false;
            }
            for (List<?> entry : names) {
                if (entry.size() >= 2 && Integer.valueOf(7).equals(entry.get(0))
                        && HOST.equals(String.valueOf(entry.get(1)))) {
                    return true;
                }
            }
        } catch (Exception ignored) {
            return false;
        }
        return false;
    }

    @Override
    public void onBackPressed() {
        if (webView != null && webView.canGoBack()) {
            webView.goBack();
            return;
        }
        long now = SystemClock.elapsedRealtime();
        if (now - lastBackPress > 2000) {
            lastBackPress = now;
            Toast.makeText(this, "再按一次退出 GPU 台账", Toast.LENGTH_SHORT).show();
            return;
        }
        super.onBackPressed();
    }

    @Override
    protected void onSaveInstanceState(Bundle outState) {
        super.onSaveInstanceState(outState);
        if (webView != null) {
            webView.saveState(outState);
        }
    }

    @Override
    protected void onPause() {
        CookieManager.getInstance().flush();
        super.onPause();
    }

    @Override
    protected void onDestroy() {
        if (webView != null) {
            webView.destroy();
            webView = null;
        }
        super.onDestroy();
    }
}
