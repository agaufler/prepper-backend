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
        
        # Do NOT generate/send the PDF here: that sent a free copy before
        # payment and a second copy from the webhook. Delivery happens
        # only in the checkout.session.completed webhook below.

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
        session_id = session['id']

        # Stripe retries webhooks; never email the PDF twice for one
        # purchase. The event payload is a snapshot, so re-read the
        # session to see the delivered flag set by an earlier attempt.
        # Fail closed: if we cannot read the delivered flag, return 500
        # so Stripe retries instead of risking a duplicate email.
        try:
            fresh = stripe.checkout.Session.retrieve(session_id)
            fresh_metadata = fresh['metadata'].to_dict() if fresh['metadata'] else {}
        except Exception as e:
            print(f"✗ Webhook: cannot read session {session_id}: {e}")
            return jsonify({'error': 'session read failed'}), 500
        if fresh_metadata.get('pdf_delivered') == '1':
            print(f"✓ Webhook: PDF already delivered for {session_id}, skipping")
            return jsonify({'status': 'success', 'duplicate': True})

        metadata = fresh_metadata or session['metadata'].to_dict()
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
                pdf_filename = f"ultimate_prepper_{scenario.replace(' ', '_').lower()}.pdf"
                pdf_path = os.path.join('/tmp', pdf_filename)
                generate_survival_pdf(user_data, pdf_path)
                # Claim delivery BEFORE sending, and verify the write.
                # Stripe metadata is the persistent dedupe store (Render
                # filesystem is ephemeral; Resend idempotency is 24h).
                # If the claim fails, 500 -> Stripe retries, no email sent.
                claimed = stripe.checkout.Session.modify(
                    session_id,
                    metadata={**metadata, 'pdf_delivered': '1'})
                claimed_metadata = claimed['metadata'].to_dict() if claimed['metadata'] else {}
                if claimed_metadata.get('pdf_delivered') != '1':
                    print(f"✗ Webhook: pdf_delivered claim not verified for {session_id}")
                    return jsonify({'error': 'dedupe claim failed'}), 500
                try:
                    send_email_with_pdf(to_email=email, user_data=user_data,
                                        pdf_path=pdf_path,
                                        idempotency_key=f"pdf-delivery/{session_id}")
                except DuplicateDelivery:
                    print(f"✓ Webhook: duplicate delivery suppressed for {session_id}")
                    return jsonify({'status': 'success', 'duplicate': True})
                except Exception:
                    # Send failed after claiming: release the claim so
                    # Stripe's retry can deliver, then 500 to trigger it.
                    try:
                        stripe.checkout.Session.modify(
                            session_id,
                            metadata={**metadata, 'pdf_delivered': ''})
                    except Exception as release_error:
                        print(f"✗ Could not release pdf_delivered claim: {release_error}")
                    raise
                print(f"✓ Webhook: PDF generated and emailed to {email} session={session_id} event={event['id']}")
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

class DuplicateDelivery(Exception):
    pass

def send_email_with_pdf(to_email, user_data, pdf_path, idempotency_key=None):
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
    
    # Send email via Resend HTTP API (Render free tier blocks SMTP ports)
    resend_key = os.getenv("RESEND_API_KEY")
    if not resend_key:
        raise Exception("RESEND_API_KEY not set")
    import base64
    import requests
    with open(pdf_path, 'rb') as f:
        pdf_b64 = base64.b64encode(f.read()).decode()
    payload = {
        'from': FROM_EMAIL,
        'to': [to_email],
        'subject': msg['Subject'],
        'text': body,
        'attachments': [{
            'filename': os.path.basename(pdf_path),
            'content': pdf_b64,
        }],
    }
    headers = {'Authorization': f'Bearer {resend_key}',
               'Content-Type': 'application/json'}
    if idempotency_key:
        headers['Idempotency-Key'] = idempotency_key
    resp = requests.post(
        'https://api.resend.com/emails',
        headers=headers,
        json=payload,
        timeout=30,
    )
    if resp.status_code == 409 and 'invalid_idempotent_request' in resp.text:
        # Same purchase already emailed within Resend's 24h window.
        raise DuplicateDelivery(resp.text[:200])
    if resp.status_code not in (200, 201):
        raise Exception(f"Resend API error {resp.status_code}: {resp.text[:500]}")
    print(f"Email sent successfully to {to_email}")

if __name__ == "__main__":
    print("Starting Prepper Guide Backend Server...")
    print(f"Email configured: {FROM_EMAIL}")
    port = int(os.environ.get("PORT", 5001))
    app.run(host="0.0.0.0", port=port)
