import subprocess
import sys
import os

def run_script(script_name):
    print(f"\n[RUNNING] {script_name}...")
    try:
        result = subprocess.run([sys.executable, f"scripts/{script_name}"], capture_output=False, check=True)
        print(f"✅ {script_name} PASSED.")
        return True
    except subprocess.CalledProcessError:
        print(f"❌ {script_name} FAILED.")
        return False

def main():
    print("="*60)
    print("SHADOW VALIDATION: LOCKDOWN REGRESSION AUDIT")
    print("="*60)
    
    scripts = [
        "audit_indicator_parity_full.py",  # Indicator Accuracy
        "audit_signal_parity.py",         # Core Logic Parity
        "session_parity_validator.py",    # Rehydration & Restart Parity
        "audit_synthetic_determinism.py"  # Synthetic Candle Authority
    ]
    
    failed = []
    for script in scripts:
        if not run_script(script):
            failed.append(script)
            
    print("\n" + "="*60)
    if not failed:
        print("✅ ALL REGRESSION CHECKS PASSED.")
        print("ENGINE REMAINS ARCHITECTURALLY STABLE.")
    else:
        print(f"❌ REGRESSION DETECTED in: {', '.join(failed)}")
        print("ENGINE LOCKDOWN BREACHED. REMEDIATION REQUIRED.")
        sys.exit(1)
    print("="*60)

if __name__ == "__main__":
    main()
