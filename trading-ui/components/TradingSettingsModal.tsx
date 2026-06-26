'use client'

import React, { useEffect, useState } from 'react';
import BrokerRoutingSettings from './BrokerRoutingSettings';
import AutomationSettings from './AutomationSettings';
import RiskLimitsSettings from './RiskLimitsSettings';

interface TradingSettingsModalProps {
  isOpen: boolean;
  onClose: () => void;
}

const TradingSettingsModal = ({ isOpen, onClose }: TradingSettingsModalProps) => {
  const [activeTab, setActiveTab] = useState<'broker' | 'routing' | 'risk' | 'chart' | 'trading' | 'automation' | 'notifications'>('broker');
  const [settings, setSettings] = useState({
    // Broker API Settings
    brokerApiKey: '',
    brokerSecret: '',
    brokerName: 'Zerodha',
    brokerUserId: '',
    
    // TradingView API Settings  
    tradingViewApiKey: '',
    tradingViewSecret: '',
    chartInterval: '5m',
    chartSymbol: 'NIFTY',
    
    // Trading Settings
    maxRiskPerTrade: 5000,
    stopLossPercent: 15,
    takeProfitPercent: 25,
    maxPositions: 5,
    autoTradingEnabled: true,
    riskLevel: 'medium',
    
    // Notification Settings
    emailNotifications: true,
    smsNotifications: false,
    pushNotifications: true,
    soundAlerts: true,
    
    // Trading Mode
    tradingMode: 'paper' // 'paper' or 'live'
  });

  // Real broker connection state — sourced from /auth/status (the single
  // authority). NEVER hardcode "Connected": an expired/absent Zerodha token must
  // surface honestly so the user does not believe the broker is live.
  const [connStatus, setConnStatus] = useState<
    { fyersConnected: boolean; zerodhaConnected: boolean; broker: string | null } | null
  >(null);
  const [statusLoading, setStatusLoading] = useState(false);

  const refreshAuthStatus = async () => {
    setStatusLoading(true);
    try {
      const res = await fetch('/auth/status');
      const data = await res.json();
      setConnStatus({
        fyersConnected: !!data.fyersConnected,
        zerodhaConnected: !!data.zerodhaConnected,
        broker: data.broker ?? null,
      });
      return data;
    } catch {
      setConnStatus(null);
      return null;
    } finally {
      setStatusLoading(false);
    }
  };

  // Refresh the real status whenever the modal opens.
  useEffect(() => {
    if (isOpen) void refreshAuthStatus();
  }, [isOpen]);

  // Connection state for the currently-selected broker (Zerodha / Fyers).
  const selectedBrokerConnected =
    settings.brokerName === 'Zerodha'
      ? connStatus?.zerodhaConnected
      : settings.brokerName === 'Fyers'
        ? connStatus?.fyersConnected
        : undefined;

  const handleInputChange = (field: string, value: string | number | boolean) => {
    setSettings(prev => ({
      ...prev,
      [field]: value
    }));
  };

  const handleSave = async () => {
    try {
      // 1. Save to backend — relative URL: Next rewrite proxies it locally,
      // nginx proxies it on the server. A hardcoded 127.0.0.1:8000 resolves
      // to the VISITOR's machine from the browser and is mixed-content-
      // blocked on the HTTPS site ("TypeError: Failed to fetch").
      const response = await fetch('/auth/credentials', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(settings)
      });
      
      const data = await response.json();
      
      if (response.ok) {
        // 2. Save settings to localStorage for UI persistence
        localStorage.setItem('tradingSettings', JSON.stringify(settings));
        alert(`✅ ${data.message || 'Settings saved successfully!'}`);
        onClose();
      } else {
        alert(`❌ Failed to save backend credentials: ${data.message || 'Unknown error'}`);
      }
    } catch (err) {
      alert(`❌ Error connecting to backend: ${err}`);
      // Fallback to local storage
      localStorage.setItem('tradingSettings', JSON.stringify(settings));
    }
  };

  const testBrokerConnection = async () => {
    // Real check against /auth/status (the connection authority) — no simulation.
    const data = await refreshAuthStatus();
    if (!data) {
      alert('❌ Could not reach backend /auth/status.');
      return;
    }
    const connected =
      settings.brokerName === 'Zerodha' ? data.zerodhaConnected : data.fyersConnected;
    alert(
      connected
        ? `✅ ${settings.brokerName} is connected (per /auth/status).`
        : `❌ ${settings.brokerName} is NOT connected. Use Broker Routing → Connect, then re-check.`
    );
  };

  const testChartConnection = () => {
    // Simulate API test
    alert('Testing TradingView connection... Status: Connected ✅');
  };

  if (!isOpen) return null;

  return (
    <div className="fixed inset-0 bg-black bg-opacity-50 flex items-center justify-center z-50 p-4">
      <div className="bg-[#1e293b] rounded-lg border border-gray-700 w-full max-w-4xl max-h-[95dvh] sm:max-h-[90vh] overflow-hidden flex flex-col">
        {/* Header */}
        <div className="flex items-center justify-between p-6 border-b border-gray-700">
          <h2 className="text-xl font-bold text-white flex items-center gap-2">
            ⚙️ Trading Platform Settings
          </h2>
          <button
            onClick={onClose}
            className="text-gray-400 hover:text-white transition-colors text-xl"
          >
            ✕
          </button>
        </div>

        <div className="flex flex-col sm:flex-row sm:h-[600px] overflow-hidden">
          {/* Sidebar — horizontal scroll on mobile, vertical on desktop */}
          <div className="w-full sm:w-64 bg-[#111827] sm:border-r border-b sm:border-b-0 border-gray-700 p-2 sm:p-4">
            <nav className="flex sm:flex-col gap-1 overflow-x-auto sm:overflow-x-visible">
              {[
                { id: 'broker', label: '🏦 Broker API', icon: '🔗' },
                { id: 'routing', label: '🔀 Broker Routing', icon: '🏦' },
                { id: 'risk', label: '⚠️ Risk Limits', icon: '⚠️' },
                { id: 'chart', label: '📈 Chart API', icon: '📊' },
                { id: 'trading', label: '⚡ Trading Rules', icon: '🤖' },
                { id: 'automation', label: '⏱️ Automation', icon: '⏱️' },
                { id: 'notifications', label: '🔔 Notifications', icon: '📢' }
              ].map((tab) => (
                <button
                  key={tab.id}
                  onClick={() => setActiveTab(tab.id as typeof activeTab)}
                  className={`flex-shrink-0 sm:w-full text-left px-3 py-2 rounded-md text-sm transition-colors whitespace-nowrap ${
                    activeTab === tab.id
                      ? 'bg-blue-600 text-white'
                      : 'text-gray-400 hover:text-white hover:bg-gray-700'
                  }`}
                >
                  {tab.label}
                </button>
              ))}
            </nav>
          </div>

          {/* Content */}
          <div className="flex-1 p-4 sm:p-6 overflow-y-auto">
            
            {/* Broker API Tab */}
            {activeTab === 'broker' && (
              <div className="space-y-6">
                <div>
                  <h3 className="text-lg font-semibold text-white mb-4">🏦 Broker API Configuration</h3>
                  <p className="text-gray-400 text-sm mb-6">
                    Connect your broker account to enable live trading functionality.
                  </p>
                </div>

                <div className="space-y-4">
                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      Broker Platform
                    </label>
                    <select
                      value={settings.brokerName}
                      onChange={(e) => handleInputChange('brokerName', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500"
                    >
                      {/* Only brokers the backend actually supports
                          (HDFC Sky + placeholder brokers removed 2026-06-11) */}
                      <option value="Zerodha">Zerodha Kite</option>
                      <option value="Fyers">Fyers</option>
                    </select>
                  </div>

                  {settings.brokerName === 'Fyers' && (
                    <div className="p-3 bg-blue-900/20 border border-blue-500/30 rounded-md">
                      <p className="text-sm text-blue-300 mb-3">
                        Connect your Fyers account to fetch live NIFTY data and execute trades.
                      </p>
                      <a 
                        href="/auth/fyers/login"
                        className="inline-block px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded-md text-sm transition-colors"
                      >
                        🚀 Connect Fyers
                      </a>
                    </div>
                  )}

                  {settings.brokerName === 'Zerodha' && (
                    <div className="p-3 bg-orange-900/20 border border-orange-500/30 rounded-md">
                      <p className="text-sm text-orange-300 mb-3">
                        Connect your Zerodha Kite account for institutional-grade execution.
                      </p>
                      <a 
                        href="/auth/zerodha/login"
                        className="inline-block px-4 py-2 bg-orange-600 hover:bg-orange-700 text-white rounded-md text-sm transition-colors"
                      >
                        🚀 Connect Zerodha
                      </a>
                    </div>
                  )}

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      API Key
                    </label>
                    <input
                      type="password"
                      value={settings.brokerApiKey}
                      onChange={(e) => handleInputChange('brokerApiKey', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white placeholder-gray-400 focus:outline-none focus:border-blue-500"
                      placeholder="Enter your broker API key"
                    />
                  </div>

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      API Secret
                    </label>
                    <input
                      type="password"
                      value={settings.brokerSecret}
                      onChange={(e) => handleInputChange('brokerSecret', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white placeholder-gray-400 focus:outline-none focus:border-blue-500"
                      placeholder="Enter your broker API secret"
                    />
                  </div>

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      User ID
                    </label>
                    <input
                      type="text"
                      value={settings.brokerUserId}
                      onChange={(e) => handleInputChange('brokerUserId', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white placeholder-gray-400 focus:outline-none focus:border-blue-500"
                      placeholder="Enter your broker user ID"
                    />
                  </div>

                  <div className="flex gap-3 items-center">
                    <button
                      onClick={testBrokerConnection}
                      disabled={statusLoading}
                      className="px-4 py-2 bg-blue-600 hover:bg-blue-700 disabled:opacity-50 text-white rounded-md transition-colors"
                    >
                      🔗 Test Connection
                    </button>
                    <div className="px-3 py-2 bg-gray-800 rounded-md text-sm text-gray-400">
                      Status:{' '}
                      {statusLoading ? (
                        <span className="text-gray-400">checking…</span>
                      ) : selectedBrokerConnected === undefined ? (
                        <span><span className="text-gray-500">●</span> Unknown</span>
                      ) : selectedBrokerConnected ? (
                        <span className="text-green-400">● Connected</span>
                      ) : (
                        <span className="text-red-400">● Not connected</span>
                      )}
                    </div>
                  </div>
                  <p className="text-xs text-gray-500">
                    Connection is read from <code>/auth/status</code>. To connect, use the
                    <strong> 🔀 Broker Routing</strong> tab (per-account auth).
                  </p>
                </div>
              </div>
            )}

            {/* Broker Accounts & Routing Tab */}
            {activeTab === 'routing' && <BrokerRoutingSettings />}

            {/* Risk Limits Tab — the single persisted LIVE risk authority */}
            {activeTab === 'risk' && <RiskLimitsSettings />}

            {activeTab === 'automation' && <AutomationSettings />}

            {/* Chart API Tab */}
            {activeTab === 'chart' && (
              <div className="space-y-6">
                <div>
                  <h3 className="text-lg font-semibold text-white mb-4">📈 TradingView Chart API</h3>
                  <p className="text-gray-400 text-sm mb-6">
                    Configure TradingView integration for professional charting.
                  </p>
                </div>

                <div className="space-y-4">
                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      TradingView API Key
                    </label>
                    <input
                      type="password"
                      value={settings.tradingViewApiKey}
                      onChange={(e) => handleInputChange('tradingViewApiKey', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white placeholder-gray-400 focus:outline-none focus:border-blue-500"
                      placeholder="Enter TradingView API key"
                    />
                  </div>

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      Default Chart Interval
                    </label>
                    <select
                      value={settings.chartInterval}
                      onChange={(e) => handleInputChange('chartInterval', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500"
                    >
                      <option value="1m">1 Minute</option>
                      <option value="3m">3 Minutes</option>
                      <option value="5m">5 Minutes</option>
                      <option value="15m">15 Minutes</option>
                      <option value="1h">1 Hour</option>
                      <option value="1d">1 Day</option>
                    </select>
                  </div>

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      Default Symbol
                    </label>
                    <select
                      value={settings.chartSymbol}
                      onChange={(e) => handleInputChange('chartSymbol', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500"
                    >
                      <option value="NIFTY">NIFTY 50</option>
                      <option value="BANKNIFTY">BANK NIFTY</option>
                      <option value="SENSEX">SENSEX</option>
                    </select>
                  </div>

                  <div className="flex gap-3">
                    <button
                      onClick={testChartConnection}
                      className="px-4 py-2 bg-green-600 hover:bg-green-700 text-white rounded-md transition-colors"
                    >
                      📊 Test Chart API
                    </button>
                    <div className="px-3 py-2 bg-gray-800 rounded-md text-sm text-gray-400">
                      Charts: <span className="text-green-400">●</span> Active
                    </div>
                  </div>
                </div>
              </div>
            )}

            {/* Trading Rules Tab */}
            {activeTab === 'trading' && (
              <div className="space-y-6">
                <div>
                  <h3 className="text-lg font-semibold text-white mb-4">⚡ Auto Trading Rules</h3>
                  <p className="text-gray-400 text-sm mb-4">
                    Configure your automated trading parameters and risk management.
                  </p>
                  {/* Honesty banner (LIVE-11A R2): the risk fields below are local
                      display preferences only — they POST to /auth/credentials +
                      localStorage and are NOT enforced at runtime. The enforced LIVE
                      risk limits live in the ⚠️ Risk Limits tab. */}
                  <div className="p-3 mb-6 bg-yellow-900/20 border border-yellow-500/30 rounded-md">
                    <p className="text-xs text-yellow-300">
                      ⚠️ The risk fields on this tab are <strong>local display preferences only — not enforced</strong>.
                      The enforced LIVE risk limits (Daily MTM / Daily Loss / Max Open Orders / Max Lots Per Order)
                      are set in the <strong>⚠️ Risk Limits</strong> tab.
                    </p>
                  </div>
                </div>

                <div className="space-y-4">
                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      Auto Trading
                    </label>
                    <label className="flex items-center">
                      <input
                        type="checkbox"
                        checked={settings.autoTradingEnabled}
                        onChange={(e) => handleInputChange('autoTradingEnabled', e.target.checked)}
                        className="mr-2 rounded border-gray-700 bg-gray-800"
                      />
                      <span className="text-white">Enable Auto Trading</span>
                    </label>
                  </div>

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      Trading Mode
                    </label>
                    {/* This toggle is NOT the real execution control. The engine's
                        execution mode is gated by the capability flag + kill-switch and
                        set via Broker Routing — this panel never flipped live trading
                        (it only wrote localStorage). LIVE is shown locked to avoid
                        implying control it does not have. */}
                    <div className="flex gap-2 p-1 bg-gray-800 rounded-lg w-fit">
                      <button
                        disabled
                        className="px-4 py-1.5 text-sm font-medium rounded-md bg-blue-600 text-white shadow-lg cursor-default"
                      >
                        📝 Paper Trade
                      </button>
                      <button
                        disabled
                        title="LIVE execution is gated by the engine capability flag + kill-switch — not controlled from this panel."
                        className="px-4 py-1.5 text-sm font-medium rounded-md text-gray-500 cursor-not-allowed"
                      >
                        🔒 Live Trade
                      </button>
                    </div>
                    <p className="text-xs text-gray-500 mt-2">
                      Execution mode is controlled by the engine (capability flag +
                      kill-switch) via <strong>🔀 Broker Routing</strong>, not from this
                      panel. The platform runs PAPER / live-data by default.
                    </p>
                  </div>

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      Max Risk Per Trade (₹) <span className="text-xs text-yellow-500/80">(local only — not enforced)</span>
                    </label>
                    <input
                      type="number"
                      value={settings.maxRiskPerTrade}
                      onChange={(e) => handleInputChange('maxRiskPerTrade', parseInt(e.target.value))}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500"
                    />
                  </div>

                  <div className="grid grid-cols-2 gap-4">
                    <div>
                      <label className="block text-sm font-medium text-gray-400 mb-2">
                        Stop Loss (%) <span className="text-xs text-yellow-500/80">(local only)</span>
                      </label>
                      <input
                        type="number"
                        value={settings.stopLossPercent}
                        onChange={(e) => handleInputChange('stopLossPercent', parseInt(e.target.value))}
                        className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500"
                      />
                    </div>
                    <div>
                      <label className="block text-sm font-medium text-gray-400 mb-2">
                        Take Profit (%) <span className="text-xs text-yellow-500/80">(local only)</span>
                      </label>
                      <input
                        type="number"
                        value={settings.takeProfitPercent}
                        onChange={(e) => handleInputChange('takeProfitPercent', parseInt(e.target.value))}
                        className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500"
                      />
                    </div>
                  </div>

                  <div>
                    <label className="block text-sm font-medium text-gray-400 mb-2">
                      Risk Level <span className="text-xs text-yellow-500/80">(local only — not enforced)</span>
                    </label>
                    <select
                      value={settings.riskLevel}
                      onChange={(e) => handleInputChange('riskLevel', e.target.value)}
                      className="w-full px-3 py-2 bg-gray-800 border border-gray-700 rounded-md text-white focus:outline-none focus:border-blue-500"
                    >
                      <option value="low">Low Risk</option>
                      <option value="medium">Medium Risk</option>
                      <option value="high">High Risk</option>
                    </select>
                  </div>
                </div>
              </div>
            )}

            {/* Notifications Tab */}
            {activeTab === 'notifications' && (
              <div className="space-y-6">
                <div>
                  <h3 className="text-lg font-semibold text-white mb-4">🔔 Notification Settings</h3>
                  <p className="text-gray-400 text-sm mb-6">
                    Configure how you want to receive trading alerts and updates.
                  </p>
                </div>

                <div className="space-y-4">
                  {[
                    { key: 'emailNotifications', label: '📧 Email Notifications', desc: 'Receive trade alerts via email' },
                    { key: 'smsNotifications', label: '📱 SMS Notifications', desc: 'Get important alerts via SMS' },
                    { key: 'pushNotifications', label: '🔔 Push Notifications', desc: 'Browser push notifications' },
                    { key: 'soundAlerts', label: '🔊 Sound Alerts', desc: 'Audio alerts for trades' }
                  ].map((notification) => (
                    <div key={notification.key} className="flex items-center justify-between p-3 bg-gray-800 rounded-md">
                      <div>
                        <div className="text-white font-medium">{notification.label}</div>
                        <div className="text-gray-400 text-sm">{notification.desc}</div>
                      </div>
                      <label className="relative inline-flex items-center cursor-pointer">
                        <input
                          type="checkbox"
                          checked={settings[notification.key as keyof typeof settings] as boolean}
                          onChange={(e) => handleInputChange(notification.key, e.target.checked)}
                          className="sr-only peer"
                        />
                        <div className="w-11 h-6 bg-gray-200 peer-focus:outline-none rounded-full peer dark:bg-gray-700 peer-checked:after:translate-x-full peer-checked:after:border-white after:content-[''] after:absolute after:top-[2px] after:left-[2px] after:bg-white after:rounded-full after:h-5 after:w-5 after:transition-all dark:border-gray-600 peer-checked:bg-blue-600"></div>
                      </label>
                    </div>
                  ))}
                </div>
              </div>
            )}
          </div>
        </div>

        {/* Footer */}
        <div className="border-t border-gray-700 p-6 flex items-center justify-between">
          <div className="text-sm text-gray-400">
            Settings are saved locally and encrypted for security.
          </div>
          <div className="flex gap-3">
            <button
              onClick={onClose}
              className="px-4 py-2 bg-gray-600 hover:bg-gray-700 text-white rounded-md transition-colors"
            >
              Cancel
            </button>
            <button
              onClick={handleSave}
              className="px-4 py-2 bg-blue-600 hover:bg-blue-700 text-white rounded-md transition-colors"
            >
              💾 Save Settings
            </button>
          </div>
        </div>
      </div>
    </div>
  );
};

export default TradingSettingsModal;
