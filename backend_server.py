"""
Backend Server for Ultimate Prepper Guide
Handles payment processing with Stripe and PDF delivery via email
"""

from flask import Flask, request, jsonify
from flask_cors import CORS
import stripe
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.mime.base import MIMEBase
from email import encoders
import os
import json
from datetime import datetime
from dotenv import load_dotenv

# Load environment variables
load_dotenv()

app = Flask(__name__)
CORS(app)  # Enable CORS for frontend

# Stripe Configuration
stripe.api_key = os.getenv('STRIPE_SECRET_KEY')
STRIPE_PUBLISHABLE_KEY = os.getenv('STRIPE_PUBLISHABLE_KEY')

# Email Configuration (SendGrid SMTP)

SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.sendgrid.net")
SMTP_PORT = int(os.getenv("SMTP_PORT", "587"))

SMTP_USERNAME = os.getenv("SMTP_USERNAME", "apikey")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD") or os.getenv("SENDGRID_API_KEY")

FROM_EMAIL = os.getenv("FROM_EMAIL") or os.getenv("EMAIL_ADDRESS")

# Price in cents ($5.99 = 599 cents)
PRODUCT_PRICE = 599

@app.route('/api/config', methods=['GET'])
def get_config():
    """Return Stripe publishable key to frontend"""
    return jsonify({
        'publishableKey': STRIPE_PUBLISHABLE_KEY,
        'price': PRODUCT_PRICE
    })

@app.route('/api/create-checkout-session', methods=['POST'])
def create_checkout_session():
    """Create a Stripe Checkout Session"""
    try:
        data = request.json
        
        # Import survival_pdf_lib for PDF generation
        from survival_pdf_lib import generate_survival_pdf
        
        # Generate PDF first
        pdf_filename = f"ultimate_prepper_{data.get('scenario', 'guide').replace(' ', '_').lower()}_{datetime.now().strftime('%Y%m%d%H%M%S')}.pdf"
        pdf_path = os.path.join('/tmp', pdf_filename)
        generate_survival_pdf(data, pdf_path)
        
        # Send email immediately with PDF (for test mode simplicity)
        # In production, this would be done via webhook after payment confirmation
        try:
            send_email_with_pdf(
                to_email=data.get('email'),
                user_data=data,
                pdf_path=pdf_path
            )
            print(f"✓ Email sent to {data.get('email')}")
        except Exception as e:
            print(f"✗ Email error: {e}")
            # Continue anyway - don't block checkout
        
        # Create Checkout Session
        session = stripe.checkout.Session.create(
            line_items=[{
                'price_data': {
                    'currency': 'usd',
                    'product_data': {
                        'name': f'Ultimate Prepper Guide - {data.get("scenario", "Survival")} Checklist',
                        'description': f'Personalized for {data.get("location", "your location")}',
                    },
                    'unit_amount': PRODUCT_PRICE,
                },
                'quantity': 1,
            }],
            mode='payment',
            success_url = f"https://ultimateprepperguide.org/?success=true&email={data.get('email', '')}",
            cancel_url='https://ultimateprepperguide.org/?canceled=true', 
            customer_email=data.get('email'),
            payment_intent_data={'receipt_email': data.get('email')},
            metadata={
                'scenario': data.get('scenario'),
                'email': data.get('email'),
                'location': data.get('location'),
                'household_size': data.get('householdSize'),
                'pdf_path': pdf_path
            }
        )
        
        return jsonify({
            'sessionId': session.id
        })
        
    except Exception as e:
        return jsonify({'error': str(e)}), 403

@app.route('/api/webhook', methods=['POST'])
def stripe_webhook():
    """Handle Stripe webhook for successful payments"""
    payload = request.data
    sig_header = request.headers.get('Stripe-Signature')
    
    try:
        event = stripe.Webhook.construct_event(
            payload, sig_header, os.getenv('STRIPE_WEBHOOK_SECRET', '')
        )
    except ValueError:
        return 'Invalid payload', 400
    except stripe.error.SignatureVerificationError:
        return 'Invalid signature', 400
    
    # Handle successful payment
    if event['type'] == 'checkout.session.completed':
        session = event['data']['object']
        
        metadata = session['metadata'].to_dict()
        email = metadata.get('email')
        scenario = metadata.get('scenario', 'guide')

        if email:
            try:
                from survival_pdf_lib import generate_survival_pdf
                user_data = {
                    'email': email,
                    'scenario': scenario,
                    'location': metadata.get('location', ''),
                    'householdSize': metadata.get('household_size', '1'),
                    'climate': metadata.get('climate', ''),
                    'experience': metadata.get('experience', ''),
                    'considerations': metadata.get('considerations', ''),
                    'supplies': metadata.get('supplies', ''),
                }
                pdf_filename = f"ultimate_prepper_{scenario.replace(' ', '_').lower()}_{datetime.now().strftime('%Y%m%d%H%M%S')}.pdf"
                pdf_path = os.path.join('/tmp', pdf_filename)
                generate_survival_pdf(user_data, pdf_path)
                send_email_with_pdf(to_email=email, user_data=user_data, pdf_path=pdf_path)
                print(f"✓ Webhook: PDF generated and emailed to {email}")
                try:
                    os.remove(pdf_path)
                except:
                    pass
            except Exception as e:
                print(f"✗ Webhook error for {email}: {e}")
                return jsonify({'error': str(e)}), 500
    
    return jsonify({'status': 'success'})

@app.route('/api/create-payment-intent', methods=['POST'])
def create_payment():
    """Create a Stripe Payment Intent"""
    try:
        data = request.json
        
        # Create PaymentIntent
        intent = stripe.PaymentIntent.create(
            amount=PRODUCT_PRICE,
            currency='usd',
            metadata={
                'scenario': data.get('scenario'),
                'email': data.get('email'),
                'location': data.get('location'),
                'household_size': data.get('householdSize')
            }
        )
        
        return jsonify({
            'clientSecret': intent.client_secret
        })
        
    except Exception as e:
        return jsonify({'error': str(e)}), 403

@app.route('/api/payment-success', methods=['POST'])
def payment_success():
    """
    Called after successful payment
    Generates PDF and sends via email
    """
    try:
        data = request.json
        user_data = data.get('userData', {})
        payment_intent_id = data.get('paymentIntentId')
        
        # Verify payment with Stripe
        intent = stripe.PaymentIntent.retrieve(payment_intent_id)
        
        if intent.status != 'succeeded':
            return jsonify({'error': 'Payment not completed'}), 400
        
        # Generate PDF
        pdf_path = generate_pdf_for_user(user_data)
        
        # Send email with PDF
        send_email_with_pdf(
            to_email=user_data.get('email'),
            user_data=user_data,
            pdf_path=pdf_path
        )
        
        return jsonify({
            'success': True,
            'message': 'PDF sent to your email!'
        })
        
    except Exception as e:
        print(f"Error in payment_success: {str(e)}")
        return jsonify({'error': str(e)}), 500

def generate_pdf_for_user(user_data):
    """Generate personalized PDF based on user data"""
    scenario = user_data.get('scenario', 'EMP Attack')
    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    filename = f"{scenario.replace(' ', '_')}_{timestamp}.pdf"
    output_path = f"/tmp/{filename}"
    
    # Create placeholder PDF (replace with your actual PDF generator)
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(output_path)
    c.drawString(100, 750, f"Your {scenario} Survival Guide")
    c.drawString(100, 730, f"Location: {user_data.get('location')}")
    c.drawString(100, 710, f"Household: {user_data.get('householdSize')} people")
    c.drawString(100, 690, f"Climate: {user_data.get('climate')}")
    c.drawString(100, 650, "This is a placeholder PDF.")
    c.drawString(100, 630, "Your actual personalized checklist will be generated here.")
    c.save()
    
    return output_path

def send_email_with_pdf(to_email, user_data, pdf_path):
    """Send email with PDF attachment"""
    
    scenario = user_data.get('scenario', 'Survival')
    
    # Create message
    msg = MIMEMultipart()
    msg['From'] = FROM_EMAIL
    msg['To'] = to_email
    msg['Subject'] = f'Your {scenario} Survival Guide - Ready to Download!'
    
    # Email body
    body = f"""Hi there!

Thank you for your purchase! Your personalized {scenario} Survival Guide is attached to this email.

Your Profile:
• Scenario: {scenario}
• Location: {user_data.get('location')}
• Household Size: {user_data.get('householdSize')} people
• Climate: {user_data.get('climate')}
• Experience Level: {user_data.get('experience')}

What's Inside Your Guide:
✓ Complete supply checklist with specific brands
✓ Quantities customized for your household size
✓ Priority levels (Critical → High → Medium → Low)
✓ Detailed explanations for why each item matters
✓ 72-hour action plan
✓ Storage and organization tips

Tips for Using Your Guide:
1. Print a copy and keep it with your emergency supplies
2. Check off items as you acquire them
3. Review and update your supplies every 6 months
4. Share relevant sections with family members

Questions or issues? Simply reply to this email.

Stay safe and prepared!

Best regards,
The Ultimate Prepper Team
"""
    
    msg.attach(MIMEText(body, 'plain'))
    
    # Attach PDF
    with open(pdf_path, 'rb') as attachment:
        part = MIMEBase('application', 'octet-stream')
        part.set_payload(attachment.read())
        encoders.encode_base64(part)
        part.add_header('Content-Disposition', f'attachment; filename={os.path.basename(pdf_path)}')
        msg.attach(part)
    
    # Send email via SendGrid HTTP API (Render free tier blocks SMTP ports)
    sendgrid_key = os.getenv("SENDGRID_API_KEY") or SMTP_PASSWORD
    if sendgrid_key:
        import base64
        import requests
        with open(pdf_path, 'rb') as f:
            pdf_b64 = base64.b64encode(f.read()).decode()
        payload = {
            'personalizations': [{'to': [{'email': to_email}]}],
            'from': {'email': FROM_EMAIL},
            'subject': msg['Subject'],
            'content': [{'type': 'text/plain', 'value': body}],
            'attachments': [{
                'content': pdf_b64,
                'filename': os.path.basename(pdf_path),
                'type': 'application/pdf',
                'disposition': 'attachment',
            }],
        }
        resp = requests.post(
            'https://api.sendgrid.com/v3/mail/send',
            headers={'Authorization': f'Bearer {sendgrid_key}', 'Content-Type': 'application/json'},
            json=payload,
            timeout=30,
        )
        if resp.status_code not in (200, 202):
            raise Exception(f"SendGrid API error {resp.status_code}: {resp.text[:500]}")
    else:
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT)
        server.starttls()
        server.login(SMTP_USERNAME, SMTP_PASSWORD)
        server.sendmail(FROM_EMAIL, to_email, msg.as_string())
        server.quit()
    print(f"Email sent successfully to {to_email}")

if __name__ == "__main__":
    print("Starting Prepper Guide Backend Server...")
    print(f"Email configured: {FROM_EMAIL}")
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=port)
