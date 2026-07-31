'use client'

import React, { useState, useRef, useEffect } from "react";
import { usePathname } from "next/navigation";
import {
  BarChart3, TrendingUp, Settings, ShieldX, FileText, FlaskConical,
  LineChart, Bot,
} from "lucide-react";

interface ChatMessage {
  id: number;
  type: 'user' | 'ai';
  message: string;
  timestamp: string;
  analysis?: {
    action: 'BUY' | 'SELL' | 'HOLD';
    confidence: number;
    target?: number;
    stopLoss?: number;
    reasoning: string;
  };
}

interface SidebarProps {
  isMobileMenuOpen: boolean;
  /** Desktop pin state. Collapsed (false) = 56px icon rail, still visible.
   *  Expanded (true) = 224px labelled rail, overlaying content. */
  isSidebarVisible: boolean;
  onSettingsClick: () => void;
  onTradingClick: () => void;
  /** Pins the rail open. Used by icon-only actions that need the expanded width
   *  (currently the AI Assistant chat panel). */
  onExpand: () => void;
  onClose: () => void;
}

/**
 * Sidebar — pin-only icon rail.
 *
 * Previously a 224px panel that translated fully off-canvas, so every toggle
 * shifted the page content by 224px and the nav was either in the way or gone.
 * Now: always visible at 56px on lg+, pinned open to 224px via the ⋮ toggle.
 * The expanded state OVERLAYS content (the aside is position:fixed and MainLayout
 * reserves a constant 56px), so pinning never reflows the tables.
 *
 * Below lg the old off-canvas drawer behaviour is kept unchanged — a 56px rail is
 * not useful on a phone, and `isMobileMenuOpen` still drives it.
 *
 * REMOVED (2026-07-31): the user identity card. Every value in it was a literal —
 * "Yuvraj", "Premium User", "Today 9:15 AM", and a hardcoded TD2024001/2/3 account
 * list whose "+ Add New Account" fired an alert('coming soon'). `selectedAccount`
 * fed only its own display. The card's Status field read `killSwitchActive`, which
 * could never become true: `confirmKillSwitch` had no caller, so the value was a
 * constant "ACTIVE", not a signal. All of that state is gone with the card, along
 * with the unreachable kill-switch confirmation modal it fronted.
 *
 * The KILL SWITCH button itself is KEPT — already disabled with an honest "Future
 * control" tooltip, which is what the UI-honesty rule requires for a control with
 * no backend owner yet.
 */
const Sidebar: React.FC<SidebarProps> = ({
  isMobileMenuOpen, isSidebarVisible, onSettingsClick, onTradingClick, onExpand, onClose,
}) => {
  const [showAIChat, setShowAIChat] = useState(false);
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      id: 1,
      type: 'ai',
      message: "🤖 Hi! I'm your AI Trading Assistant. Ask me about market trends, NIFTY analysis, or trading strategies!",
      timestamp: new Date().toLocaleTimeString()
    }
  ]);
  const [inputMessage, setInputMessage] = useState('');
  const [isTyping, setIsTyping] = useState(false);
  const messagesEndRef = useRef<HTMLDivElement>(null);

  const scrollToBottom = () => {
    messagesEndRef.current?.scrollIntoView({ behavior: "smooth" });
  };

  useEffect(() => {
    scrollToBottom();
  }, [messages]);

  const generateAIResponse = (userMessage: string): ChatMessage => {
    const lowerMessage = userMessage.toLowerCase();

    if (lowerMessage.includes('nifty') || lowerMessage.includes('market')) {
      return {
        id: Date.now(),
        type: 'ai',
        message: "📊 NIFTY Analysis:",
        timestamp: new Date().toLocaleTimeString(),
        analysis: {
          action: Math.random() > 0.5 ? 'BUY' : 'SELL',
          confidence: Math.round(75 + Math.random() * 20),
          target: 25950 + Math.round((Math.random() - 0.5) * 200),
          stopLoss: 25800 + Math.round((Math.random() - 0.5) * 100),
          reasoning: "Strong support at 25,800. RSI oversold. Bullish divergence detected."
        }
      };
    }

    if (lowerMessage.includes('vix')) {
      return {
        id: Date.now(),
        type: 'ai',
        message: "📈 VIX at 14.2 suggests moderate volatility. Good for option writing strategies.",
        timestamp: new Date().toLocaleTimeString()
      };
    }

    const responses = [
      "I can help with market analysis. Try asking about NIFTY or VIX trends!",
      "What trading strategy are you considering? I can provide insights.",
      "Current market shows mixed signals. Any specific stock you're tracking?"
    ];

    return {
      id: Date.now(),
      type: 'ai',
      message: responses[Math.floor(Math.random() * responses.length)],
      timestamp: new Date().toLocaleTimeString()
    };
  };

  const handleSendMessage = () => {
    if (!inputMessage.trim()) return;

    const userMessage: ChatMessage = {
      id: Date.now(),
      type: 'user',
      message: inputMessage,
      timestamp: new Date().toLocaleTimeString()
    };

    setMessages(prev => [...prev, userMessage]);
    setInputMessage('');
    setIsTyping(true);

    setTimeout(() => {
      const aiResponse = generateAIResponse(inputMessage);
      setMessages(prev => [...prev, aiResponse]);
      setIsTyping(false);
    }, 1000);
  };

  const handleKeyPress = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter') {
      handleSendMessage();
    }
  };

  const handleMenuClick = (callback?: () => void) => {
    onClose();
    callback?.();
  };

  const pathname = usePathname();

  // `expanded` drives labels. On mobile the drawer is always the full labelled
  // width; on desktop it follows the pin. One flag, so a label can never render
  // in a 56px rail.
  const expanded = isMobileMenuOpen || isSidebarVisible;

  const navBase =
    "flex items-center w-full rounded-md py-2 text-sm font-medium transition-colors";
  const navPad = expanded ? "px-3 space-x-3" : "px-0 justify-center";
  const navInactive = "text-slate-300 hover:bg-white/5 hover:text-white";
  const navActive = "bg-blue-500/15 text-white border border-blue-500/30";
  const navClass = (href?: string) =>
    `${navBase} ${navPad} ${href && pathname === href ? navActive : navInactive}`;

  // Every item keeps the exact href / action it had before the rail refactor.
  const items: {
    name: string; Icon: React.ElementType; href?: string; action?: () => void;
  }[] = [
    { name: "Dashboard", Icon: BarChart3, href: "/" },
    { name: "Trade Settings", Icon: TrendingUp, action: onTradingClick },
    { name: "My Trades", Icon: FileText, href: "/trades" },
    { name: "Settings", Icon: Settings, action: onSettingsClick },
    { name: "Backtest Lab", Icon: FlaskConical, href: "/backtest" },
  ];

  return (
    <aside
      style={{ background: 'var(--bg-1)', borderRight: '1px solid var(--line)' }}
      className={`
        fixed top-14 lg:top-24 left-0 bottom-0 z-50 w-56
        transition-[transform,width] duration-200
        ${isMobileMenuOpen ? 'translate-x-0' : '-translate-x-full'}
        lg:translate-x-0 ${isSidebarVisible ? 'lg:w-56' : 'lg:w-14'}
      `}>
      <nav className={`h-full overflow-y-auto overflow-x-hidden py-4 ${expanded ? 'px-3' : 'px-2'}`}>

        {/* Kill switch — safety control, so it stays first and keeps its disabled
            state and tooltip. Icon-only in the 56px rail (tooltip carries the
            meaning), labelled once pinned open. */}
        <div className="mb-4">
          <button
            disabled
            title="Future control: blocks new entries for the trading day. Does not square off active trades."
            className={`w-full flex items-center justify-center rounded-lg border border-red-500/40 bg-red-500/10 text-red-300/70 cursor-not-allowed ${
              expanded ? 'space-x-2 p-3' : 'p-2'
            }`}
          >
            <ShieldX className="w-5 h-5 shrink-0" />
            {expanded && <span className="font-bold tracking-wide">KILL SWITCH</span>}
          </button>
          {expanded && (
            <p className="text-xs mt-2 text-center" style={{ color: 'var(--text-mid)' }}>
              Future: blocks new entries for the day
            </p>
          )}
        </div>

        <ul className="space-y-1">
          {items.map(({ name, Icon, href, action }) => (
            <li key={name}>
              {href ? (
                <a
                  href={href}
                  onClick={() => handleMenuClick()}
                  className={navClass(href)}
                  title={expanded ? undefined : name}
                  aria-label={name}
                >
                  <Icon size={18} className="shrink-0" />
                  {expanded && <span>{name}</span>}
                </a>
              ) : (
                <button
                  onClick={() => handleMenuClick(action)}
                  className={navClass()}
                  title={expanded ? undefined : name}
                  aria-label={name}
                >
                  <Icon size={18} className="shrink-0" />
                  {expanded && <span>{name}</span>}
                </button>
              )}
            </li>
          ))}

          {/* AI Analysis — isolated module, keeps its purple treatment */}
          <li>
            <a
              href="/ai-analysis"
              onClick={() => handleMenuClick()}
              title={expanded ? undefined : 'AI Analysis'}
              aria-label="AI Analysis"
              className={`${navBase} ${navPad} ${
                pathname === '/ai-analysis'
                  ? 'bg-purple-500/15 text-purple-200 border border-purple-500/30'
                  : 'text-purple-300 hover:bg-purple-500/10 hover:text-purple-200'
              }`}
            >
              <LineChart size={18} className="shrink-0" />
              {expanded && <span>AI Analysis</span>}
            </a>
          </li>

          {/* AI Assistant — mock/random, labelled Preview. When collapsed the chat
              panel has nowhere to render, so the icon pins the rail open first. */}
          <li>
            <button
              onClick={() => {
                if (!expanded) { onExpand(); setShowAIChat(true); return; }
                setShowAIChat(v => !v);
              }}
              title="Future assistant will use backend strategy and market snapshots. Currently uses mock/random responses."
              aria-label="AI Assistant (preview)"
              className={`${navBase} ${navPad} text-white bg-gradient-to-r from-blue-600 to-purple-600 hover:from-blue-700 hover:to-purple-700`}
            >
              <Bot size={18} className="shrink-0" />
              {expanded && (
                <>
                  <span>AI Assistant</span>
                  <span className="text-xs bg-amber-500/70 text-amber-100 px-2 py-0.5 rounded-full ml-auto">Preview</span>
                </>
              )}
            </button>
          </li>

          {/* AI Chat Interface — expanded only (needs the width) */}
          {showAIChat && expanded && (
            <li className="mt-2">
              <div className="bg-gray-900 rounded-lg border border-gray-700">
                <div className="px-3 pt-2 pb-1 border-b border-gray-700/60">
                  <p className="text-[10px] text-amber-400/80 leading-tight">
                    ⚠ Preview — responses are mock/random and do not reflect real market data or backend strategy state.
                  </p>
                </div>
                <div className="h-64 overflow-y-auto p-3 space-y-2">
                  {messages.map((msg) => (
                    <div key={msg.id} className={`${msg.type === 'user' ? 'text-right' : 'text-left'}`}>
                      <div className={`inline-block max-w-[90%] rounded-lg p-2 text-xs ${
                        msg.type === 'user'
                          ? 'bg-blue-600 text-white'
                          : 'bg-gray-800 text-gray-100'
                      }`}>
                        <div>{msg.message}</div>

                        {msg.analysis && (
                          <div className="mt-2 bg-gray-950 rounded p-2 border border-gray-600">
                            <div className="flex items-center justify-between mb-1">
                              <span className={`px-1 py-0.5 rounded text-xs font-bold ${
                                msg.analysis.action === 'BUY' ? 'bg-green-600' : 'bg-red-600'
                              }`}>
                                {msg.analysis.action}
                              </span>
                              <span className="text-xs text-gray-400">
                                {msg.analysis.confidence}%
                              </span>
                            </div>

                            {msg.analysis.target && (
                              <div className="text-xs space-y-0.5">
                                <div className="flex justify-between">
                                  <span className="text-gray-400">Target:</span>
                                  <span className="text-green-400">₹{msg.analysis.target}</span>
                                </div>
                                <div className="flex justify-between">
                                  <span className="text-gray-400">SL:</span>
                                  <span className="text-red-400">₹{msg.analysis.stopLoss}</span>
                                </div>
                              </div>
                            )}

                            <div className="mt-1 text-xs text-gray-300 leading-tight">
                              {msg.analysis.reasoning}
                            </div>
                          </div>
                        )}

                        <div className="text-xs text-gray-400 mt-1">
                          {msg.timestamp}
                        </div>
                      </div>
                    </div>
                  ))}

                  {isTyping && (
                    <div className="text-left">
                      <div className="inline-block bg-gray-800 text-gray-100 rounded-lg p-2 text-xs">
                        <div className="flex items-center space-x-1">
                          <span className="typing-dot"></span>
                          <span className="typing-dot"></span>
                          <span className="typing-dot"></span>
                          <span className="text-gray-400 ml-2">AI thinking...</span>
                        </div>
                      </div>
                    </div>
                  )}

                  <div ref={messagesEndRef} />
                </div>

                <div className="p-2 border-t border-gray-700">
                  <div className="flex space-x-2">
                    <input
                      type="text"
                      value={inputMessage}
                      onChange={(e) => setInputMessage(e.target.value)}
                      onKeyPress={handleKeyPress}
                      placeholder="Ask about NIFTY, VIX..."
                      className="flex-1 px-2 py-1 bg-gray-800 border border-gray-600 rounded text-white text-xs focus:outline-none focus:border-blue-500"
                    />
                    <button
                      onClick={handleSendMessage}
                      disabled={!inputMessage.trim()}
                      className="px-2 py-1 bg-blue-600 hover:bg-blue-700 disabled:bg-gray-600 text-white rounded text-xs transition-colors"
                    >
                      Send
                    </button>
                  </div>
                </div>
              </div>
            </li>
          )}
        </ul>

        <style jsx>{`
          .typing-dot {
            display: inline-block;
            width: 3px;
            height: 3px;
            border-radius: 50%;
            background-color: #9ca3af;
            animation: typing 1.4s infinite ease-in-out;
          }
          .typing-dot:nth-child(1) { animation-delay: -0.32s; }
          .typing-dot:nth-child(2) { animation-delay: -0.16s; }
          @keyframes typing {
            0%, 80%, 100% { transform: scale(0); opacity: 0.5; }
            40% { transform: scale(1); opacity: 1; }
          }
        `}</style>
      </nav>
    </aside>
  );
};

export default Sidebar;
