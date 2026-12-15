import React from 'react';
import { Link } from 'react-router-dom';
import SEO from '../components/SEO';

const TermsOfService = () => {
  return (
    <div className="min-h-screen bg-gradient-to-br from-gray-50 to-blue-50 dark:from-gray-900 dark:to-gray-800 py-8 sm:py-12 px-4 sm:px-6 lg:px-8 transition-colors duration-200">
      <SEO />
      <div className="max-w-4xl mx-auto">
        {/* Header */}
        <div className="mb-8">
          <Link to="/" className="inline-flex items-center text-primary-600 dark:text-primary-400 hover:text-primary-700 dark:hover:text-primary-300 mb-6 font-medium transition-colors group">
            <svg className="w-5 h-5 mr-2 group-hover:-translate-x-1 transition-transform" fill="none" stroke="currentColor" viewBox="0 0 24 24">
              <path strokeLinecap="round" strokeLinejoin="round" strokeWidth={2} d="M15 19l-7-7 7-7" />
            </svg>
            Back to home
          </Link>
          <div className="bg-white dark:bg-gray-800 rounded-xl shadow-lg border border-gray-200 dark:border-gray-700 p-6 sm:p-8">
            <h1 className="text-4xl sm:text-5xl font-bold text-gray-900 dark:text-white mb-2">Terms of Service</h1>
            <p className="text-sm text-gray-500 dark:text-gray-400">Last Updated: December 14, 2026</p>
          </div>
        </div>

        {/* Content */}
        <div className="bg-white dark:bg-gray-800 rounded-xl shadow-lg border border-gray-200 dark:border-gray-700 p-6 sm:p-10 space-y-10">
          {/* Section 1 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">1. Acceptance of Terms</h2>
            <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
              By accessing and using AretaCare™, whether through the web application or the iOS app, you agree to be bound by these Terms of Service. If you do not agree to these terms, please do not use this application.
            </p>
          </section>

          {/* Section 2 - Eligibility */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">2. Eligibility</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare is intended for use by individuals who are at least 18 years old and reside in the United States. By creating an account, you represent and warrant that:
              </p>
              <ul className="list-disc list-inside space-y-2 text-gray-700 dark:text-gray-300 pl-4">
                <li>You are at least 18 years of age</li>
                <li>You reside in the United States</li>
                <li>You will use AretaCare only for lawful, personal purposes within the United States</li>
              </ul>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare is not available to users outside the United States. We do not make any representations that the service is appropriate or available for use in other locations. If you access AretaCare from outside the United States, you do so at your own risk and are responsible for compliance with local laws.
              </p>
            </div>
          </section>

          {/* Section 3 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">3. Open Source Project</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare is an open source project released under the MIT License with Commons Clause restrictions. The source code is available on{' '}
                <a href="https://github.com/artificiallyhuman/aretacare" target="_blank" rel="noopener noreferrer" className="text-primary-600 hover:text-primary-700 font-medium underline">
                  GitHub
                </a>.
              </p>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare is operated by AretaCare LLC, a limited liability company registered in Illinois. For inquiries, bug reports, and contributions, please visit the GitHub repository.
              </p>
            </div>
          </section>

          {/* Section 4 - Supported Platforms */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">4. Supported Platforms</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare is available on the following platforms:
              </p>
              <ul className="list-disc list-inside space-y-2 text-gray-700 dark:text-gray-300 pl-4">
                <li><strong>Web application:</strong> Accessible via modern web browsers</li>
                <li><strong>iOS app:</strong> Requires iOS 17.0 or later. Available for iPhone and iPad.</li>
                <li><strong>CarPlay and HomeView:</strong> Talk conversations in a CarPlay-compatible vehicle, from an iPhone with iOS 26.4 or later, and on Apple HomeView, which shows the same CarPlay screen at home (iOS 27.3 or later). Answers are spoken, not shown on the screen. CarPlay and HomeView are part of the iOS app and are covered by its subscription.</li>
              </ul>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Features and functionality are generally consistent across platforms, though some platform-specific differences may exist (e.g., biometric lock, push notifications, Talk, CarPlay and HomeView are iOS-only). We do not guarantee feature parity across all platforms at all times.
              </p>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Use of the iOS app is also subject to the Apple Media Services Terms and Conditions, including the Licensed Application End User License Agreement (EULA).
              </p>
            </div>
          </section>

          {/* Section 5 - Pricing and Subscriptions */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">5. Pricing, Subscriptions, and Billing</h2>
            <div className="space-y-6">
              <div>
                <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-3">Web Application — Free</h3>
                <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                  The AretaCare web application is <strong>free to use</strong>. No subscription, payment, or payment method is required to create an account or to access any feature through a web browser.
                </p>
              </div>

              <div>
                <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-3">iOS App — Subscription Required</h3>
                <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base mb-3">
                  Use of the AretaCare iOS app requires an auto-renewing subscription (billed monthly or yearly) purchased through the Apple App Store. New subscribers receive a 7-day free trial.
                </p>
                <ul className="list-disc list-inside space-y-2 text-gray-700 dark:text-gray-300 pl-4">
                  <li><strong>Billing:</strong> Payment is charged to your Apple ID account at confirmation of purchase (or at the end of the free trial). All payment processing is handled by Apple — we never receive your payment card details.</li>
                  <li><strong>Free trial:</strong> The 7-day free trial converts to a paid subscription unless you cancel at least 24 hours before the trial ends. Any unused portion of the trial is forfeited when you purchase a subscription.</li>
                  <li><strong>Auto-renewal:</strong> Subscriptions renew automatically unless auto-renew is turned off at least 24 hours before the end of the current billing period.</li>
                  <li><strong>Cancellation:</strong> You can manage or cancel your subscription at any time in your App Store account settings. Deleting the app does not cancel your subscription.</li>
                  <li><strong>Refunds:</strong> Because payments are processed by Apple, refunds are governed by Apple&apos;s policies and must be requested from Apple (via reportaproblem.apple.com or App Store support).</li>
                  <li><strong>Price changes:</strong> Subscription prices may change. If they do, Apple will notify you in accordance with App Store rules, and where required, will ask you to consent before a new price applies.</li>
                </ul>
              </div>

              <div>
                <h3 className="text-lg font-semibold text-gray-900 dark:text-white mb-3">One Account, Both Platforms</h3>
                <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                  Your AretaCare account works on both platforms. An iOS subscription is required only for access through the iOS app — the same account can always be used for free on the web. Cancelling your iOS subscription does not delete your account or your data; you can continue using AretaCare through the web application.
                </p>
              </div>
            </div>
          </section>

          {/* Section 6 - Medical Disclaimer */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">6. Medical Disclaimer</h2>
            <div className="space-y-4">
              <div className="bg-amber-50 dark:bg-amber-900/30 border-l-4 border-amber-500 dark:border-amber-600 p-5 rounded-r-lg">
                <p className="text-amber-900 dark:text-amber-200 font-semibold mb-3 flex items-start">
                  <svg className="w-6 h-6 mr-2 flex-shrink-0 mt-0.5" fill="currentColor" viewBox="0 0 20 20">
                    <path fillRule="evenodd" d="M8.257 3.099c.765-1.36 2.722-1.36 3.486 0l5.58 9.92c.75 1.334-.213 2.98-1.742 2.98H4.42c-1.53 0-2.493-1.646-1.743-2.98l5.58-9.92zM11 13a1 1 0 11-2 0 1 1 0 012 0zm-1-8a1 1 0 00-1 1v3a1 1 0 002 0V6a1 1 0 00-1-1z" clipRule="evenodd" />
                  </svg>
                  <span>IMPORTANT: AretaCare is an AI-powered information assistant and is NOT a substitute for professional medical advice, diagnosis, or treatment.</span>
                </p>
              </div>
              <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-5">
                <p className="text-gray-700 dark:text-gray-300 font-medium mb-3">This application:</p>
                <ul className="space-y-2 text-gray-700 dark:text-gray-300">
                  <li className="flex items-center">
                    <span className="text-red-500 mr-2">✗</span>
                    <span>Does NOT provide medical diagnoses</span>
                  </li>
                  <li className="flex items-center">
                    <span className="text-red-500 mr-2">✗</span>
                    <span>Does NOT recommend or adjust medications</span>
                  </li>
                  <li className="flex items-center">
                    <span className="text-red-500 mr-2">✗</span>
                    <span>Does NOT predict medical outcomes</span>
                  </li>
                  <li className="flex items-center">
                    <span className="text-red-500 mr-2">✗</span>
                    <span>Should NOT be used for medical emergencies</span>
                  </li>
                </ul>
              </div>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base font-semibold">
                Always consult qualified healthcare professionals for any medical decisions. In case of emergency, call 911 or your local emergency services immediately.
              </p>
            </div>
          </section>

          {/* Section 7 - AI-Generated Content Disclaimer */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">7. AI-Generated Content Disclaimer</h2>
            <div className="space-y-4">
              <div className="bg-red-50 dark:bg-red-900/30 border-l-4 border-red-500 dark:border-red-600 p-5 rounded-r-lg">
                <p className="text-red-900 dark:text-red-200 font-semibold mb-3 flex items-start">
                  <svg className="w-6 h-6 mr-2 flex-shrink-0 mt-0.5" fill="currentColor" viewBox="0 0 20 20">
                    <path fillRule="evenodd" d="M8.257 3.099c.765-1.36 2.722-1.36 3.486 0l5.58 9.92c.75 1.334-.213 2.98-1.742 2.98H4.42c-1.53 0-2.493-1.646-1.743-2.98l5.58-9.92zM11 13a1 1 0 11-2 0 1 1 0 012 0zm-1-8a1 1 0 00-1 1v3a1 1 0 002 0V6a1 1 0 00-1-1z" clipRule="evenodd" />
                  </svg>
                  <span>IMPORTANT: AI-generated content may contain errors, omissions, or inaccuracies.</span>
                </p>
              </div>

              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare uses artificial intelligence to generate various types of content. By using this application, you acknowledge and agree that:
              </p>

              <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-5">
                <ul className="space-y-3 text-gray-700 dark:text-gray-300">
                  <li className="flex items-start">
                    <span className="text-amber-500 mr-2 mt-1 font-bold">!</span>
                    <span><strong>AI is not infallible:</strong> Journal entries, daily digests, Health Profiles, transcriptions, document summaries, and chat responses may contain errors or misinterpretations</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-amber-500 mr-2 mt-1 font-bold">!</span>
                    <span><strong>Not a substitute for professional review:</strong> Always verify AI-generated medical information with qualified healthcare professionals before making any decisions</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-amber-500 mr-2 mt-1 font-bold">!</span>
                    <span><strong>No clinical accuracy guarantee:</strong> We do not guarantee clinical accuracy, completeness, or reliability of any AI-generated content</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-amber-500 mr-2 mt-1 font-bold">!</span>
                    <span><strong>User verification required:</strong> You are responsible for reviewing and verifying all AI-generated content before relying on it</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-amber-500 mr-2 mt-1 font-bold">!</span>
                    <span><strong>Transcription limitations:</strong> Audio transcriptions may contain errors, especially for medical terminology, accented speech, or poor audio quality</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-amber-500 mr-2 mt-1 font-bold">!</span>
                    <span><strong>Document analysis limitations:</strong> AI categorization and summarization of documents may miss important details or misinterpret content</span>
                  </li>
                </ul>
              </div>

              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base font-semibold">
                Always consult qualified healthcare professionals to verify any health-related information. Do not rely solely on AI-generated content for medical decisions.
              </p>
            </div>
          </section>

          {/* Section 8 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">8. No Warranties</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare is provided "AS IS" and "AS AVAILABLE" without any warranties of any kind, either express or implied, including but not limited to:
              </p>
              <ul className="list-disc list-inside space-y-2 text-gray-700 dark:text-gray-300 dark:text-gray-300 pl-4">
                <li>Warranties of merchantability or fitness for a particular purpose</li>
                <li>Warranties regarding accuracy, reliability, or completeness of information</li>
                <li>Warranties regarding availability, security, or error-free operation</li>
              </ul>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                The developers, contributors, and maintainers of AretaCare make no representations or warranties regarding the accuracy of AI-generated content.
              </p>
            </div>
          </section>

          {/* Section 9 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">9. Direct-to-Consumer Use and HIPAA Status</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare is a direct-to-consumer tool designed for personal use by patients and caregivers. It is not a HIPAA-covered service, does not integrate with healthcare provider systems, and is not intended to serve as a medical record system.
              </p>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Healthcare providers should not use AretaCare as part of their clinical record or workflow. We recommend keeping your own copies of important medical information.
              </p>
            </div>
          </section>

          {/* Section 10 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">10. User Responsibilities</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">You are responsible for:</p>
              <ul className="list-disc list-inside space-y-2 text-gray-700 dark:text-gray-300 dark:text-gray-300 pl-4">
                <li>Verifying your email address during registration before accessing AretaCare features</li>
                <li>Maintaining the confidentiality of your account credentials, including passwords and MFA backup codes</li>
                <li>Managing your trusted devices and revoking access from devices you no longer use or control</li>
                <li>All activities that occur under your account</li>
                <li>Ensuring the accuracy of information you provide</li>
                <li>Making your own independent medical decisions with qualified healthcare providers</li>
                <li>Backing up any important information stored in the application</li>
                <li>Obtaining proper consent before sharing care session data with collaborators (see Section 11)</li>
                <li>Having the right to add other people's information, such as the medical records of the person you care for</li>
                <li>Getting permission from anyone else whose voice you record, in an audio recording or a Talk conversation, including passengers who can be heard during a Talk conversation in the car. Some states, including California, Florida, Illinois, and Washington, require the consent of everyone being recorded</li>
                <li>Choosing where you use Talk: answers about the person you care for are spoken aloud, so in CarPlay anyone in the car can hear them, and on HomeView anyone in the room can hear them and see the care session&apos;s name and who it is shared with. If other people use your car or share your home, you can turn off Use in CarPlay &amp; HomeView in the iOS app (Settings → Security)</li>
                <li>In CarPlay: using AretaCare only when it is safe and lawful to do so, keeping your attention on driving, and waiting until you are parked to read or review anything in the app. AretaCare does not replace emergency services; in an emergency, call 911</li>
                <li>On iOS: keeping your device software up to date and not circumventing device security measures (jailbreaking)</li>
                <li>On iOS: logging out before transferring, selling, or disposing of your device to prevent unauthorized access to your account</li>
              </ul>
            </div>
          </section>

          {/* Section 11 - Session Sharing Consent */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">11. Care Session Sharing and Consent</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare allows you to share care sessions with other users. When adding a collaborator, you must confirm that you have the right to share the information in that care session.
              </p>
              <div className="bg-blue-50 dark:bg-blue-900/30 border-l-4 border-blue-500 dark:border-blue-600 p-5 rounded-r-lg">
                <p className="text-blue-900 dark:text-blue-200 font-semibold mb-3">Consent Requirement</p>
                <p className="text-blue-800 dark:text-blue-300 text-sm leading-relaxed">
                  Before sharing a care session, you must acknowledge: "I confirm I have the right to share the information in this care session with the collaborator I'm adding. If I'm the patient, this is my consent. If I'm a caregiver, I have the patient's permission to share it."
                </p>
              </div>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                By sharing a care session, you represent and warrant that:
              </p>
              <ul className="list-disc list-inside space-y-2 text-gray-700 dark:text-gray-300 pl-4">
                <li>If you are the patient whose information is in the care session, you consent to sharing it with the specified collaborator</li>
                <li>If you are a caregiver or family member, you have obtained explicit permission from the patient to share their information</li>
                <li>You understand that collaborators will have full access to all data in the shared care session, including conversations, journal entries, documents, and audio recordings</li>
                <li>You accept responsibility for ensuring the collaborator is an appropriate recipient of this information</li>
              </ul>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base font-semibold">
                AretaCare is not responsible for unauthorized sharing of patient information. Care session owners are solely responsible for obtaining proper consent before adding collaborators.
              </p>
            </div>
          </section>

          {/* Section 12 - Email Communications */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">12. Email Communications</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                By creating an account, you consent to receive automated email notifications from AretaCare. These emails are essential for account security and session management.
              </p>
              <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-5">
                <p className="text-gray-700 dark:text-gray-300 font-medium mb-3">You will receive emails for:</p>
                <ul className="space-y-2 text-gray-700 dark:text-gray-300">
                  <li className="flex items-start">
                    <span className="text-primary-600 mr-2 mt-1">•</span>
                    <span><strong>Password changes:</strong> Security notification when your password is changed</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-primary-600 mr-2 mt-1">•</span>
                    <span><strong>Email changes:</strong> Notification to your old email when your account email is updated</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-primary-600 mr-2 mt-1">•</span>
                    <span><strong>Care session collaboration:</strong> Notifications when collaborators are added or removed from care sessions</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-primary-600 mr-2 mt-1">•</span>
                    <span><strong>Password reset:</strong> Password reset links when requested</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-primary-600 mr-2 mt-1">•</span>
                    <span><strong>MFA changes:</strong> Notifications when multi-factor authentication is enabled or disabled</span>
                  </li>
                  <li className="flex items-start">
                    <span className="text-primary-600 mr-2 mt-1">•</span>
                    <span><strong>Backup code usage:</strong> Alerts when a backup code is used to sign in</span>
                  </li>
                </ul>
              </div>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Security-related email notifications (password changes, email changes, MFA changes) cannot be disabled as they help protect your account.
              </p>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Emails do not contain sensitive medical information from your care sessions. They contain only basic account information necessary for security notifications.
              </p>
            </div>
          </section>

          {/* Section 13 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">13. Limitation of Liability</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                To the maximum extent permitted by applicable law, AretaCare and its developers shall not be liable for any indirect, incidental, special, consequential, or punitive damages resulting from your use of the application. This limitation does not affect any rights that cannot be waived under applicable law.
              </p>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Nothing in these terms excludes or limits liability for fraud, gross negligence, or any other liability that cannot be excluded by law.
              </p>
            </div>
          </section>

          {/* Section 14 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">14. Third-Party Services</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">AretaCare uses third-party services including:</p>
              <div className="grid gap-4 sm:grid-cols-3">
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">OpenAI</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For AI-powered features and transcription</p>
                </div>
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">AWS S3</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For document and audio storage</p>
                </div>
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">Render</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For server and database hosting</p>
                </div>
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">Cloudflare</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For network security</p>
                </div>
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">Apple</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For App Store subscription payments, iOS push notifications, biometric auth, Keychain storage, and CarPlay (which shows the app on your car&apos;s screen, or on HomeView at home, and may use that device&apos;s microphone and speakers)</p>
                </div>
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">RevenueCat</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For iOS subscription management</p>
                </div>
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">Sentry</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For error monitoring (no health information)</p>
                </div>
                <div className="bg-gray-50 dark:bg-gray-700 rounded-lg p-4 border border-gray-200 dark:border-gray-600">
                  <h3 className="font-semibold text-gray-900 dark:text-white mb-2">Email Provider</h3>
                  <p className="text-sm text-gray-600 dark:text-gray-300">For account and sharing emails</p>
                </div>
              </div>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Your use of these services through AretaCare is subject to their respective terms of service and privacy policies.
              </p>
            </div>
          </section>

          {/* Section 15 - Data Use */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">15. Data Use and Privacy</h2>
            <div className="space-y-4">
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                AretaCare never sells your personal data or shares it with hospitals, insurers, advertisers, or data brokers.
              </p>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                Nor do we create, sell, license, or share aggregate statistics, de-identified data sets, or &ldquo;insights&rdquo; from your information. It is used only to provide AretaCare to you and the people you invite. The{' '}
                <Link to="/privacy" className="text-primary-600 hover:text-primary-700 font-medium underline">Privacy Policy</Link>{' '}
                (Section 13) and{' '}
                <Link to="/health-data-privacy" className="text-primary-600 hover:text-primary-700 font-medium underline">Consumer Health Data Privacy Policy</Link>{' '}
                set out these commitments in full.
              </p>
              <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
                You retain full control over your data and can delete it at any time from Settings. When you delete your data, it is removed from our database and file storage immediately; copies in our automatic database backups are deleted within 7 days (see Privacy Policy Section 8).
              </p>
            </div>
          </section>

          {/* Section 16 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">16. Modifications to Terms</h2>
            <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
              We reserve the right to modify these Terms of Service at any time. Changes will be effective immediately upon posting. Your continued use of AretaCare after changes constitutes acceptance of the modified terms.
            </p>
          </section>

          {/* Section 17 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">17. Termination</h2>
            <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
              We reserve the right to terminate or suspend your access to AretaCare at any time, without notice, for any reason, including violation of these terms.
            </p>
          </section>

          {/* Section 18 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">18. Governing Law</h2>
            <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
              These Terms of Service shall be governed by and construed in accordance with the laws of the State of Illinois, United States, without regard to its conflict of law provisions. Any disputes arising from these terms or your use of AretaCare shall be resolved in the state or federal courts located in Illinois.
            </p>
          </section>

          {/* Section 19 */}
          <section>
            <h2 className="text-2xl font-bold text-gray-900 dark:text-white mb-4 pb-2 border-b-2 border-primary-200 dark:border-primary-800">19. Contact</h2>
            <p className="text-gray-700 dark:text-gray-300 leading-relaxed text-base">
              For questions or support, please contact us at{' '}
              <a href="mailto:support@aretacare.com" className="text-primary-600 hover:text-primary-700 font-medium underline">
                support@aretacare.com
              </a>.
            </p>
          </section>

          {/* Copyright */}
          <section className="bg-gray-50 dark:bg-gray-700 rounded-lg p-6 border border-gray-200 dark:border-gray-600">
            <p className="text-center text-gray-600 dark:text-gray-300 text-sm">
              Copyright © 2025-2026 AretaCare LLC. Released under the MIT License with Commons Clause.
            </p>
          </section>
        </div>
      </div>
    </div>
  );
};

export default TermsOfService;
