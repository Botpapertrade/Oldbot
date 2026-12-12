TRADING ASSISTANT v2.8 - STREAMLIT CLOUD DEPENDENCY FIX

The screenshot shows ModuleNotFoundError at:
    import plotly.graph_objects as go

This means Plotly is not installed in the Streamlit Cloud environment.
Streamlit Cloud installs packages listed in requirements.txt.

Upload BOTH files to the ROOT of the GitHub repository used by Streamlit:
    app.py
    requirements.txt

Keep the Streamlit app entry point set to:
    app.py

Then in Streamlit Cloud:
1. Open Manage app.
2. Open the app settings / repository deployment page.
3. Confirm the main file path is app.py.
4. Reboot the app. If the dependency is still cached, use Reboot / Clear cache
   or make a new commit after uploading requirements.txt.
5. Wait for the build to finish. Check build logs if installation fails.

Do not upload requirements.txt inside a subfolder. It must be beside app.py
at the repository root.

The existing paper_state.json is not included in this deployment bundle.
Keep your own backup; do not commit private account data or secrets.
